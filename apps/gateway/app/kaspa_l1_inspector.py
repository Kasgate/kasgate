"""Read only Kaspa L1 inspector core: address UTXO summaries, transaction decoding, KCC-20 decoding, UTXO diffs.

Pure, pruned node friendly helpers meant to back L1 webhooks and pay per call read APIs:

* ``inspect_address_utxos``: live UTXO set summary of one address from the node's UTXO index.
* ``decode_kaspa_tx``: one transaction decoded from the network matched public Kaspa REST API.
* ``decode_kcc20_tx``: KCC-20 covenant inputs and outputs of one Testnet 10 transaction (Testnet 10 only).
* ``diff_address_utxo_snapshot``: deterministic UTXO set diff that emits ``utxo.incoming``, ``utxo.outgoing`` and
  ``utxo.confirmed`` watch events.

Nothing here signs, broadcasts, or moves funds. Every parser is strictly fail closed: malformed caller input raises
``InvalidKaspaInputError``, an unsupported network raises ``UnsupportedNetworkError``, an unknown transaction raises
``KaspaTxNotFoundError``, and node or REST trouble raises ``KaspaUpstreamError``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict

from app.kaspa_types import validate_kaspa_address
from app.pay_addresses import SettlementAddressError, _validate_kaspa
from app.settlement_verifier.kcc20 import (
    KCC20_TRANSFER_DELEGATOR_TAG_HEX,
    KCC20_TRANSFER_LEADER_TAG_HEX,
    KUSDT_TEMPLATE_HASH_HEX,
    Kcc20ParseError,
    Kcc20State,
    ParsedKcc20Input,
    kcc20_output_script_public_key,
    parse_kcc20_signature_script,
)
from app.settlement_verifier.kusdt_l1 import TN10_KUSDT_COVENANT_ID

MAINNET: Final = "kaspa:mainnet"
TESTNET_10: Final = "kaspa:testnet-10"
SUPPORTED_NETWORKS: Final[tuple[str, ...]] = (MAINNET, TESTNET_10)
REST_API_BASES: Final[dict[str, str]] = {MAINNET: "https://api.kaspa.org", TESTNET_10: "https://api-tn10.kaspa.org"}
REST_TX_QUERY: Final = "inputs=true&outputs=true&resolve_previous_outpoints=light"
REST_TIMEOUT_S: Final = 15.0
MAX_REST_BODY_BYTES: Final = 8 * 1024 * 1024

MIN_UTXO_LIMIT: Final = 1
MAX_UTXO_LIMIT: Final = 500
MAX_MIN_CONFIRMATIONS: Final = 100_000
DUST_THRESHOLD_SOMPI: Final = 100_000
MAX_SNAPSHOT_OUTPOINTS: Final = 2000
MAX_UINT32: Final = (1 << 32) - 1
MAX_UINT64: Final = (1 << 64) - 1

_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HASH_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_EVEN_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})*$")
_SCRIPT_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})+$")
_OUTPOINT_KEY_RE: Final = re.compile(r"^([0-9a-f]{64}):(0|[1-9][0-9]{0,9})$")
_DIGITS_RE: Final = re.compile(r"^[0-9]{1,20}$")
_MAX_ADDRESS_CHARS: Final = 128


# ---------------------------------------------------------------------------------------------- Errors


class UnsupportedNetworkError(ValueError):
    """The requested Kaspa network is not supported by this operation."""


class InvalidKaspaInputError(ValueError):
    """Caller supplied input (address, tx id, limit, confirmations, snapshot) is not acceptable."""


class KaspaTxNotFoundError(LookupError):
    """The public Kaspa REST API does not know this transaction (HTTP 404)."""


class KaspaUpstreamError(RuntimeError):
    """The Kaspa node or public REST API was unreachable, timed out, or returned a malformed reply."""


# ---------------------------------------------------------------------------------------------- Engine protocol


class KaspaEngineLike(Protocol):
    """The read only slice of ``app.kaspa_engine.KaspaEngine`` used here."""

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]: ...

    async def block_dag_info(self) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------------------------- Models

_MODEL_CONFIG = ConfigDict(frozen=True, extra="forbid", strict=True)


class KaspaUtxoItem(BaseModel):
    """One unspent output of an address."""

    model_config = _MODEL_CONFIG

    tx_id: str
    output_index: int
    amount_sompi: int
    block_daa_score: int
    is_coinbase: bool
    confirmations_daa: int
    script_public_key_hex: str
    script_version: int


class KaspaUtxoSummary(BaseModel):
    """Live UTXO set summary of one address. ``confirmed_sompi + unconfirmed_sompi == total_sompi`` always holds."""

    model_config = _MODEL_CONFIG

    address: str
    network: str
    virtual_daa_score: int
    utxo_count: int
    returned_count: int
    total_sompi: int
    confirmed_sompi: int
    unconfirmed_sompi: int
    largest_utxo_sompi: int
    smallest_utxo_sompi: int
    dust_utxo_count: int
    utxos: list[KaspaUtxoItem]


class KaspaTxInputItem(BaseModel):
    """One decoded transaction input. Previous outpoint fields are None when the REST reply did not resolve them."""

    model_config = _MODEL_CONFIG

    index: int
    prev_tx_id: str | None
    prev_index: int | None
    address: str | None
    amount_sompi: int | None
    signature_script_hex: str
    sequence: int | None


class KaspaTxOutputItem(BaseModel):
    """One decoded transaction output."""

    model_config = _MODEL_CONFIG

    index: int
    address: str | None
    amount_sompi: int
    script_public_key_hex: str
    script_type: str | None


class KaspaTxDecoded(BaseModel):
    """One decoded Kaspa transaction."""

    model_config = _MODEL_CONFIG

    tx_id: str
    network: str
    is_accepted: bool
    block_daa_score: int | None
    confirmations_daa: int | None
    block_time_ms: int | None
    mass: int | None
    subnetwork_id: str | None
    inputs: list[KaspaTxInputItem]
    outputs: list[KaspaTxOutputItem]
    total_input_sompi: int | None
    total_output_sompi: int
    fee_sompi: int | None


class Kcc20StateItem(BaseModel):
    """One decoded 145-byte KCC-20 state."""

    model_config = _MODEL_CONFIG

    template_hash: str
    amount_units: int
    owner_hex: str
    owner_scheme: int
    borrow_scheme: int
    borrow_guard_hex: str
    extension_commitment_hex: str
    clean_settlement_state: bool


class Kcc20DecodedInput(BaseModel):
    """One transaction input. ``is_kcc20`` is True only when its signature script is a valid KCC-20 transfer input."""

    model_config = _MODEL_CONFIG

    index: int
    is_kcc20: bool
    role: Literal["leader", "delegator"] | None
    dispatch_tag: str | None
    covenant_id: str | None
    prev_tx_id: str | None
    prev_index: int | None
    spent_state: Kcc20StateItem | None
    next_states: list[Kcc20StateItem]
    parse_error: str | None


class Kcc20DecodedOutput(BaseModel):
    """One transaction output, with the KCC-20 next state rebuilt and matched byte for byte when one applies."""

    model_config = _MODEL_CONFIG

    index: int
    is_kcc20: bool
    covenant_id: str | None
    covenant_authorizing_input: int | None
    amount_sompi: int
    address: str | None
    script_public_key_hex: str
    next_state_index: int | None
    state: Kcc20StateItem | None
    state_matches_script: bool


class Kcc20TxDecoded(BaseModel):
    """KCC-20 view of one Testnet 10 transaction. Read only decoding, not a settlement verification."""

    model_config = _MODEL_CONFIG

    tx_id: str
    network: str
    is_accepted: bool
    is_kcc20: bool
    covenant_id: str | None
    covenant_ids: list[str]
    template_hash: str | None
    dispatch_tag: str | None
    leader_input_indices: list[int]
    inputs_decoded: list[Kcc20DecodedInput]
    outputs_decoded: list[Kcc20DecodedOutput]
    known_token: Literal["kUSDT"] | None


class L1WatchEvent(BaseModel):
    """One deterministic UTXO watch event. ``event_id`` is ``f"{event_type}:{tx_id}:{output_index}"``."""

    model_config = _MODEL_CONFIG

    event_id: str
    event_type: Literal["utxo.incoming", "utxo.outgoing", "utxo.confirmed"]
    tx_id: str
    output_index: int
    amount_sompi: int
    block_daa_score: int
    confirmations_daa: int | None
    virtual_daa_score: int | None
    is_coinbase: bool


# ---------------------------------------------------------------------------------------------- Input validation


def _validate_network(network: object) -> str:
    if not isinstance(network, str) or network not in SUPPORTED_NETWORKS:
        raise UnsupportedNetworkError("network must be 'kaspa:mainnet' or 'kaspa:testnet-10'")
    return network


def _bounded_int(value: object, field: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidKaspaInputError(f"{field} must be an integer")
    if not minimum <= value <= maximum:
        raise InvalidKaspaInputError(f"{field} must be between {minimum} and {maximum}")
    return value


def _validate_address(address: object, network: str) -> str:
    if not isinstance(address, str):
        raise InvalidKaspaInputError("address must be a string")
    if not address or len(address) > _MAX_ADDRESS_CHARS or not address.isascii():
        raise InvalidKaspaInputError("address is malformed")
    try:
        _validate_kaspa(address, network)
        canonical = validate_kaspa_address(address, network)
    except (SettlementAddressError, ValueError) as exc:
        raise InvalidKaspaInputError(f"invalid Kaspa address for {network}") from exc
    except Exception as exc:  # defensive: never leak a decoder crash as an untyped error
        raise InvalidKaspaInputError(f"invalid Kaspa address for {network}") from exc
    if canonical != address:
        raise InvalidKaspaInputError(f"invalid Kaspa address for {network}")
    return canonical


def _validate_tx_id(tx_id: object) -> str:
    if not isinstance(tx_id, str) or not _TXID_RE.fullmatch(tx_id):
        raise InvalidKaspaInputError("tx_id must be 64 lowercase hex characters")
    return tx_id


# ---------------------------------------------------------------------------------------------- Reply parsing


def _u64(value: object) -> int | None:
    """A node or REST u64: nonnegative int (never bool) or a short base 10 digit string. None when malformed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= MAX_UINT64 else None
    if isinstance(value, str) and _DIGITS_RE.fullmatch(value):
        parsed = int(value)
        return parsed if parsed <= MAX_UINT64 else None
    return None


def _u32(value: object) -> int | None:
    parsed = _u64(value)
    return parsed if parsed is not None and parsed <= MAX_UINT32 else None


def _pick(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _parse_script_public_key(value: object) -> tuple[int, str] | None:
    """(version, script_hex) from the RPC form: hex with a 2 byte big endian version prefix, or {version, script}."""
    if isinstance(value, dict):
        version = _pick(value, "version")
        script = _pick(value, "scriptPublicKey", "script")
        if version is None:
            version = 0
        v = _u32(version)
        if v is None or v > 0xFFFF or not isinstance(script, str) or not _HEX_EVEN_RE.fullmatch(script):
            return None
        return v, script.lower()
    if isinstance(value, str) and len(value) >= 4 and _SCRIPT_RE.fullmatch(value):
        return int(value[:4], 16), value[4:].lower()
    return None


def _parse_utxo_entries(entries: object, virtual_daa_score: int) -> list[KaspaUtxoItem]:
    """Parse node UTXO entries, deduplicating outpoints. Conflicting duplicates fail closed."""
    if not isinstance(entries, list):
        raise KaspaUpstreamError("Kaspa node returned a malformed UTXO list")
    seen: dict[tuple[str, int], KaspaUtxoItem] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise KaspaUpstreamError("Kaspa node returned a malformed UTXO entry")
        outpoint = entry.get("outpoint")
        utxo = entry.get("utxoEntry")
        if not isinstance(outpoint, dict) or not isinstance(utxo, dict):
            raise KaspaUpstreamError("Kaspa node returned a malformed UTXO entry")
        tx_id = _pick(outpoint, "transactionId", "transaction_id")
        index = _u32(_pick(outpoint, "index"))
        amount = _u64(_pick(utxo, "amount"))
        block_daa = _u64(_pick(utxo, "blockDaaScore", "block_daa_score"))
        coinbase = _pick(utxo, "isCoinbase", "is_coinbase")
        script = _parse_script_public_key(_pick(utxo, "scriptPublicKey", "script_public_key"))
        if (
            not isinstance(tx_id, str)
            or not _HASH_RE.fullmatch(tx_id)
            or index is None
            or amount is None
            or block_daa is None
            or not isinstance(coinbase, bool)
            or script is None
        ):
            raise KaspaUpstreamError("Kaspa node returned a malformed UTXO entry")
        item = KaspaUtxoItem(
            tx_id=tx_id.lower(),
            output_index=index,
            amount_sompi=amount,
            block_daa_score=block_daa,
            is_coinbase=coinbase,
            confirmations_daa=max(0, virtual_daa_score - block_daa),
            script_public_key_hex=script[1],
            script_version=script[0],
        )
        key = (item.tx_id, item.output_index)
        previous = seen.get(key)
        if previous is not None:
            if previous != item:
                raise KaspaUpstreamError("Kaspa node returned conflicting copies of one UTXO")
            continue
        seen[key] = item
    return list(seen.values())


# ---------------------------------------------------------------------------------------------- Address UTXOs


async def _engine_virtual_daa(engine: KaspaEngineLike) -> int:
    try:
        info = await engine.block_dag_info()
    except Exception as exc:
        raise KaspaUpstreamError("Kaspa node block DAG info is unavailable") from exc
    score = _u64(info.get("virtualDaaScore")) if isinstance(info, dict) else None
    if score is None:
        raise KaspaUpstreamError("Kaspa node returned a malformed virtual DAA score")
    return score


async def inspect_address_utxos(
    address: str,
    *,
    engine: KaspaEngineLike,
    network: str,
    limit: int = 100,
    min_confirmations: int = 0,
) -> KaspaUtxoSummary:
    """Summarize the live UTXO set of ``address`` from the node's UTXO index (no archival history needed).

    Aggregates cover every UTXO of the address; ``utxos`` lists at most ``limit`` of them, newest first
    (``block_daa_score`` descending, then ``tx_id``, then ``output_index``). A UTXO counts as confirmed when
    ``confirmations_daa >= max(1, min_confirmations)``, so with ``min_confirmations == 0`` an output accepted in the
    current virtual block (depth 0) is reported as unconfirmed.
    """
    net = _validate_network(network)
    addr = _validate_address(address, net)
    lim = _bounded_int(limit, "limit", minimum=MIN_UTXO_LIMIT, maximum=MAX_UTXO_LIMIT)
    min_conf = _bounded_int(min_confirmations, "min_confirmations", minimum=0, maximum=MAX_MIN_CONFIRMATIONS)

    virtual = await _engine_virtual_daa(engine)
    try:
        entries = await engine.utxos_for_address(addr)
    except Exception as exc:
        raise KaspaUpstreamError("Kaspa node UTXO lookup is unavailable") from exc
    items = _parse_utxo_entries(entries, virtual)

    threshold = max(1, min_conf)
    total = sum(item.amount_sompi for item in items)
    confirmed = sum(item.amount_sompi for item in items if item.confirmations_daa >= threshold)
    ordered = sorted(items, key=lambda item: (-item.block_daa_score, item.tx_id, item.output_index))
    listed = ordered[:lim]
    amounts = [item.amount_sompi for item in items]
    return KaspaUtxoSummary(
        address=addr,
        network=net,
        virtual_daa_score=virtual,
        utxo_count=len(items),
        returned_count=len(listed),
        total_sompi=total,
        confirmed_sompi=confirmed,
        unconfirmed_sompi=total - confirmed,
        largest_utxo_sompi=max(amounts) if amounts else 0,
        smallest_utxo_sompi=min(amounts) if amounts else 0,
        dust_utxo_count=sum(1 for amount in amounts if amount < DUST_THRESHOLD_SOMPI),
        utxos=listed,
    )


async def fetch_address_utxos_for_watch(
    address: str,
    *,
    engine: KaspaEngineLike,
    network: str,
    max_outpoints: int = MAX_SNAPSHOT_OUTPOINTS,
) -> tuple[list[KaspaUtxoItem], int | None]:
    """Fetch up to ``max_outpoints`` newest UTXOs of ``address`` plus the virtual DAA score, for the watch diff.

    Unlike ``inspect_address_utxos`` (whose ``utxos`` list is capped at ``limit <= 500``), this returns up to
    ``MAX_SNAPSHOT_OUTPOINTS`` (2000) items, newest first, which is exactly the window
    ``diff_address_utxo_snapshot`` tracks. Feed its result straight into that diff; never pass the 500 capped
    ``inspect_address_utxos(...).utxos`` list, or older UTXOs would look spent.
    """
    net = _validate_network(network)
    addr = _validate_address(address, net)
    cap = _bounded_int(max_outpoints, "max_outpoints", minimum=1, maximum=MAX_SNAPSHOT_OUTPOINTS)
    virtual = await _engine_virtual_daa(engine)
    try:
        entries = await engine.utxos_for_address(addr)
    except Exception as exc:
        raise KaspaUpstreamError("Kaspa node UTXO lookup is unavailable") from exc
    items = _parse_utxo_entries(entries, virtual)
    ordered = sorted(items, key=lambda item: (-item.block_daa_score, item.tx_id, item.output_index))
    return ordered[:cap], virtual


# ---------------------------------------------------------------------------------------------- REST fetch


async def _fetch_rest_json(http_client: httpx.AsyncClient, url: str, *, allow_404: bool) -> tuple[int, Any]:
    try:
        response = await http_client.get(url, timeout=REST_TIMEOUT_S, headers={"accept": "application/json"})
    except httpx.TimeoutException as exc:
        raise KaspaUpstreamError("Kaspa REST API request timed out") from exc
    except httpx.HTTPError as exc:
        raise KaspaUpstreamError("Kaspa REST API request failed") from exc
    except Exception as exc:
        raise KaspaUpstreamError("Kaspa REST API request failed") from exc
    if response.status_code == 404 and allow_404:
        raise KaspaTxNotFoundError("transaction not found")
    if response.status_code != 200:
        raise KaspaUpstreamError(f"Kaspa REST API returned HTTP {response.status_code}")
    if len(response.content) > MAX_REST_BODY_BYTES:
        raise KaspaUpstreamError("Kaspa REST API reply is too large")
    try:
        return response.status_code, response.json()
    except ValueError as exc:
        raise KaspaUpstreamError("Kaspa REST API returned malformed JSON") from exc


async def _fetch_rest_tx(http_client: httpx.AsyncClient, tx_id: str, network: str) -> dict[str, Any]:
    url = f"{REST_API_BASES[network]}/transactions/{tx_id}?{REST_TX_QUERY}"
    _, body = await _fetch_rest_json(http_client, url, allow_404=True)
    if not isinstance(body, dict):
        raise KaspaUpstreamError("Kaspa REST API transaction reply is not an object")
    reported = body.get("transaction_id")
    if not isinstance(reported, str) or reported.lower() != tx_id:
        raise KaspaUpstreamError("Kaspa REST API returned another transaction")
    return body


async def _accepting_block_daa(http_client: httpx.AsyncClient, body: dict[str, Any], network: str) -> int | None:
    """DAA score of the accepting block (the REST transaction body itself carries no DAA score)."""
    inline = body.get("accepting_block_daa_score")
    if inline is not None:
        return _u64(inline)
    if body.get("is_accepted") is not True:
        return None
    block_hash = body.get("accepting_block_hash")
    if not isinstance(block_hash, str) or not _HASH_RE.fullmatch(block_hash):
        return None
    url = f"{REST_API_BASES[network]}/blocks/{block_hash.lower()}?includeTransactions=false"
    try:
        status, block = await _fetch_rest_json(http_client, url, allow_404=True)
    except (KaspaUpstreamError, KaspaTxNotFoundError):
        return None
    if status != 200 or not isinstance(block, dict) or not isinstance(block.get("header"), dict):
        return None
    verbose = block.get("verboseData")
    if isinstance(verbose, dict) and verbose.get("hash") not in (None, block_hash.lower()):
        return None
    return _u64(block["header"].get("daaScore"))


async def _engine_confirmations(
    engine: KaspaEngineLike | None, block_daa_score: int | None, is_accepted: bool
) -> int | None:
    if engine is None or block_daa_score is None or not is_accepted:
        return None
    try:
        info = await engine.block_dag_info()
    except Exception:
        return None
    virtual = _u64(info.get("virtualDaaScore")) if isinstance(info, dict) else None
    if virtual is None:
        return None
    return max(0, virtual - block_daa_score)


def _optional_u64(value: object, field: str) -> int | None:
    if value is None:
        return None
    parsed = _u64(value)
    if parsed is None:
        raise KaspaUpstreamError(f"Kaspa REST API reply has a malformed {field}")
    return parsed


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _parse_rest_inputs(raw_inputs: object) -> list[KaspaTxInputItem]:
    if not isinstance(raw_inputs, list):
        raise KaspaUpstreamError("Kaspa REST API transaction reply has no inputs")
    inputs: list[KaspaTxInputItem] = []
    for position, raw in enumerate(raw_inputs):
        if not isinstance(raw, dict):
            raise KaspaUpstreamError("Kaspa REST API reply has a malformed input")
        index = _u32(raw.get("index", position))
        sig = raw.get("signature_script")
        if index is None or not isinstance(sig, str) or not _HEX_EVEN_RE.fullmatch(sig):
            raise KaspaUpstreamError("Kaspa REST API reply has a malformed input")
        prev_tx = raw.get("previous_outpoint_hash")
        prev_tx_norm = prev_tx.lower() if isinstance(prev_tx, str) and _HASH_RE.fullmatch(prev_tx) else None
        prev_index_raw = raw.get("previous_outpoint_index")
        prev_index = _u32(prev_index_raw) if prev_index_raw is not None else None
        inputs.append(
            KaspaTxInputItem(
                index=index,
                prev_tx_id=prev_tx_norm,
                prev_index=prev_index,
                address=_optional_str(raw.get("previous_outpoint_address")),
                amount_sompi=_optional_u64(raw.get("previous_outpoint_amount"), "previous_outpoint_amount"),
                signature_script_hex=sig.lower(),
                sequence=_optional_u64(raw.get("sequence"), "sequence"),
            )
        )
    if len({item.index for item in inputs}) != len(inputs):
        raise KaspaUpstreamError("Kaspa REST API transaction reply repeats an input index")
    return sorted(inputs, key=lambda item: item.index)


def _parse_rest_outputs(raw_outputs: object) -> list[KaspaTxOutputItem]:
    if not isinstance(raw_outputs, list):
        raise KaspaUpstreamError("Kaspa REST API transaction reply has no outputs")
    outputs: list[KaspaTxOutputItem] = []
    for position, raw in enumerate(raw_outputs):
        if not isinstance(raw, dict):
            raise KaspaUpstreamError("Kaspa REST API reply has a malformed output")
        index = _u32(raw.get("index", position))
        amount = _u64(raw.get("amount"))
        script = raw.get("script_public_key")
        if index is None or amount is None or not isinstance(script, str) or not _SCRIPT_RE.fullmatch(script):
            raise KaspaUpstreamError("Kaspa REST API reply has a malformed output")
        outputs.append(
            KaspaTxOutputItem(
                index=index,
                address=_optional_str(raw.get("script_public_key_address")),
                amount_sompi=amount,
                script_public_key_hex=script.lower(),
                script_type=_optional_str(raw.get("script_public_key_type")),
            )
        )
    if len({item.index for item in outputs}) != len(outputs):
        raise KaspaUpstreamError("Kaspa REST API transaction reply repeats an output index")
    return sorted(outputs, key=lambda item: item.index)


async def decode_kaspa_tx(
    tx_id: str,
    *,
    network: str,
    http_client: httpx.AsyncClient,
    engine: KaspaEngineLike | None = None,
) -> KaspaTxDecoded:
    """Decode one transaction from the network matched public Kaspa REST API.

    ``block_daa_score`` is the DAA score of the accepting block (read from ``/blocks/{accepting_block_hash}``, or
    from an inline ``accepting_block_daa_score`` when present). ``confirmations_daa`` is filled only when ``engine``
    is given, the transaction is accepted, and the node's virtual DAA score is readable.
    """
    net = _validate_network(network)
    txid = _validate_tx_id(tx_id)
    body = await _fetch_rest_tx(http_client, txid, net)
    inputs = _parse_rest_inputs(body.get("inputs"))
    outputs = _parse_rest_outputs(body.get("outputs"))
    is_accepted = body.get("is_accepted") is True
    block_daa = await _accepting_block_daa(http_client, body, net)
    confirmations = await _engine_confirmations(engine, block_daa, is_accepted)

    total_output = sum(item.amount_sompi for item in outputs)
    total_input: int | None
    if all(item.amount_sompi is not None for item in inputs):
        total_input = sum(item.amount_sompi or 0 for item in inputs)
    else:
        total_input = None
    fee = total_input - total_output if total_input is not None and total_input >= total_output else None
    subnetwork = body.get("subnetwork_id")
    return KaspaTxDecoded(
        tx_id=txid,
        network=net,
        is_accepted=is_accepted,
        block_daa_score=block_daa,
        confirmations_daa=confirmations,
        block_time_ms=_optional_u64(body.get("block_time"), "block_time"),
        mass=_optional_u64(body.get("mass"), "mass"),
        subnetwork_id=subnetwork.lower() if isinstance(subnetwork, str) else None,
        inputs=inputs,
        outputs=outputs,
        total_input_sompi=total_input,
        total_output_sompi=total_output,
        fee_sompi=fee,
    )


# ---------------------------------------------------------------------------------------------- KCC-20 decode


def _state_item(state: Kcc20State) -> Kcc20StateItem:
    return Kcc20StateItem(
        template_hash=state.template_hash.hex(),
        amount_units=state.amount,
        owner_hex=state.owner.hex(),
        owner_scheme=state.owner_scheme,
        borrow_scheme=state.borrow_scheme,
        borrow_guard_hex=state.borrow_guard.hex(),
        extension_commitment_hex=state.extension_commitment.hex(),
        clean_settlement_state=state.is_clean_settlement_state(),
    )


def _covenant_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _HASH_RE.fullmatch(value):
        raise KaspaUpstreamError("Kaspa REST API reply has a malformed covenant_id")
    return value.lower()


def _looks_like_kcc20(signature_script_hex: str) -> bool:
    lowered = signature_script_hex.lower()
    return KCC20_TRANSFER_LEADER_TAG_HEX in lowered or KCC20_TRANSFER_DELEGATOR_TAG_HEX in lowered


async def decode_kcc20_tx(tx_id: str, *, network: str, http_client: httpx.AsyncClient) -> Kcc20TxDecoded:
    """Decode the KCC-20 covenant inputs and outputs of one Testnet 10 transaction (Testnet 10 only).

    Inputs are decoded with the KCC-20 transfer parser (leader and delegator roles, spent state, leader next states).
    Outputs carrying the covenant are paired, in order, with the leader's next states and each rebuilt P2SH locking
    script is compared byte for byte (``state_matches_script``). This is a decoder, not a settlement check.
    """
    if not isinstance(network, str) or network != TESTNET_10:
        raise UnsupportedNetworkError("KCC-20 decode is available on Testnet-10 only")
    txid = _validate_tx_id(tx_id)
    body = await _fetch_rest_tx(http_client, txid, TESTNET_10)
    raw_inputs = body.get("inputs")
    raw_outputs = body.get("outputs")
    base_inputs = _parse_rest_inputs(raw_inputs)
    base_outputs = _parse_rest_outputs(raw_outputs)

    def by_index(raw_list: object) -> dict[int, dict[str, Any]]:
        result: dict[int, dict[str, Any]] = {}
        if not isinstance(raw_list, list):
            return result
        for position, raw in enumerate(raw_list):
            if isinstance(raw, dict):
                idx = _u32(raw.get("index", position))
                if idx is not None:
                    result[idx] = raw
        return result

    raw_in_by_index = by_index(raw_inputs)
    raw_out_by_index = by_index(raw_outputs)

    inputs_decoded: list[Kcc20DecodedInput] = []
    leaders: list[tuple[int, ParsedKcc20Input]] = []
    covenant_ids: list[str] = []
    for item in base_inputs:
        raw = raw_in_by_index.get(item.index, {})
        cov = _covenant_id(raw.get("covenant_id"))
        if cov is None:
            cov = _covenant_id(raw.get("previous_outpoint_covenant_id"))
        parsed: ParsedKcc20Input | None = None
        parse_error: str | None = None
        try:
            parsed = parse_kcc20_signature_script(item.signature_script_hex)
        except Kcc20ParseError as exc:
            parse_error = exc.code
        except Exception:
            parse_error = "malformed_signature_script"
        if parsed is None and parse_error is None and (cov is not None or _looks_like_kcc20(item.signature_script_hex)):
            parse_error = "not_a_kcc20_transfer_input"
        if parsed is not None and cov is not None and cov not in covenant_ids:
            covenant_ids.append(cov)
        if parsed is not None and parsed.role == "leader":
            leaders.append((item.index, parsed))
        inputs_decoded.append(
            Kcc20DecodedInput(
                index=item.index,
                is_kcc20=parsed is not None,
                role=parsed.role if parsed is not None else None,
                dispatch_tag=parsed.dispatch_tag if parsed is not None else None,
                covenant_id=cov,
                prev_tx_id=item.prev_tx_id,
                prev_index=item.prev_index,
                spent_state=_state_item(parsed.spent_state) if parsed is not None else None,
                next_states=[_state_item(state) for state in parsed.next_states] if parsed is not None else [],
                parse_error=parse_error,
            )
        )

    out_covs: dict[int, tuple[str | None, int | None]] = {}
    for out in base_outputs:
        raw = raw_out_by_index.get(out.index, {})
        cov = _covenant_id(raw.get("covenant_id"))
        auth_raw = raw.get("covenant_authorizing_input")
        auth = _u32(auth_raw) if auth_raw is not None else None
        if auth_raw is not None and auth is None:
            raise KaspaUpstreamError("Kaspa REST API reply has a malformed covenant_authorizing_input")
        out_covs[out.index] = (cov, auth)
        if cov is not None and cov not in covenant_ids:
            covenant_ids.append(cov)

    leader_states: tuple[Kcc20State, ...] = leaders[0][1].next_states if len(leaders) == 1 else ()
    rebuilt: dict[str, int] = {}
    for k, state in enumerate(leader_states):
        try:
            rebuilt.setdefault(kcc20_output_script_public_key(state), k)
        except Kcc20ParseError:
            continue

    primary: str | None
    if TN10_KUSDT_COVENANT_ID in covenant_ids:
        primary = TN10_KUSDT_COVENANT_ID
    elif len(covenant_ids) == 1:
        primary = covenant_ids[0]
    else:
        primary = None

    outputs_decoded: list[Kcc20DecodedOutput] = []
    positional: dict[int, int] = {}
    if len(leaders) == 1 and primary is not None:
        same = [out for out in base_outputs if out_covs[out.index][0] == primary]
        if len(same) == len(leader_states):
            positional = {out.index: k for k, out in enumerate(same)}
    for out in base_outputs:
        cov, auth = out_covs[out.index]
        state_index: int | None = None
        matched = False
        if cov is not None and leader_states:
            k_script = rebuilt.get(out.script_public_key_hex)
            if k_script is not None:
                state_index, matched = k_script, True
            elif out.index in positional:
                state_index = positional[out.index]
        matched_state: Kcc20State | None = leader_states[state_index] if state_index is not None else None
        outputs_decoded.append(
            Kcc20DecodedOutput(
                index=out.index,
                is_kcc20=cov is not None or matched,
                covenant_id=cov,
                covenant_authorizing_input=auth,
                amount_sompi=out.amount_sompi,
                address=out.address,
                script_public_key_hex=out.script_public_key_hex,
                next_state_index=state_index,
                state=_state_item(matched_state) if matched_state is not None else None,
                state_matches_script=matched,
            )
        )

    any_input = any(item.is_kcc20 for item in inputs_decoded)
    any_output = any(item.is_kcc20 for item in outputs_decoded)
    is_kcc20 = any_input or any_output
    template_hash: str | None = None
    for decoded_in in inputs_decoded:
        if decoded_in.spent_state is not None:
            template_hash = decoded_in.spent_state.template_hash
            break
    if template_hash is None and any_output and primary == TN10_KUSDT_COVENANT_ID:
        template_hash = KUSDT_TEMPLATE_HASH_HEX
    if leaders:
        dispatch_tag: str | None = KCC20_TRANSFER_LEADER_TAG_HEX
    elif any_input:
        dispatch_tag = KCC20_TRANSFER_DELEGATOR_TAG_HEX
    else:
        dispatch_tag = None
    reported_cov = primary if primary is not None else (covenant_ids[0] if covenant_ids else None)
    return Kcc20TxDecoded(
        tx_id=txid,
        network=TESTNET_10,
        is_accepted=body.get("is_accepted") is True,
        is_kcc20=is_kcc20,
        covenant_id=reported_cov if is_kcc20 else None,
        covenant_ids=sorted(covenant_ids),
        template_hash=template_hash,
        dispatch_tag=dispatch_tag,
        leader_input_indices=sorted(index for index, _ in leaders),
        inputs_decoded=inputs_decoded,
        outputs_decoded=outputs_decoded,
        known_token="kUSDT" if is_kcc20 and TN10_KUSDT_COVENANT_ID in covenant_ids else None,
    )


# ---------------------------------------------------------------------------------------------- UTXO diff

_EVENT_ORDER: Final[dict[str, int]] = {"utxo.incoming": 0, "utxo.confirmed": 1, "utxo.outgoing": 2}


class _SnapEntry:
    __slots__ = ("amount_sompi", "block_daa_score", "confirmed_notified", "is_coinbase", "output_index", "tx_id")

    def __init__(
        self,
        tx_id: str,
        output_index: int,
        amount_sompi: int,
        block_daa_score: int,
        is_coinbase: bool,
        confirmed_notified: bool,
    ) -> None:
        self.tx_id = tx_id
        self.output_index = output_index
        self.amount_sompi = amount_sompi
        self.block_daa_score = block_daa_score
        self.is_coinbase = is_coinbase
        self.confirmed_notified = confirmed_notified


def _parse_prev_snapshot(prev_snapshot: object) -> dict[str, _SnapEntry]:
    if not isinstance(prev_snapshot, dict):
        raise InvalidKaspaInputError("prev_snapshot must be a dict")
    parsed: dict[str, _SnapEntry] = {}
    for key, value in prev_snapshot.items():
        match = _OUTPOINT_KEY_RE.fullmatch(key) if isinstance(key, str) else None
        if match is None or not isinstance(value, dict):
            raise InvalidKaspaInputError("prev_snapshot has a malformed outpoint entry")
        tx_id, index_text = match.group(1), match.group(2)
        index = int(index_text)
        if index > MAX_UINT32:
            raise InvalidKaspaInputError("prev_snapshot has a malformed outpoint entry")
        amount = value.get("amount_sompi")
        block_daa = value.get("block_daa_score")
        coinbase = value.get("is_coinbase", False)
        notified = value.get("confirmed_notified", False)
        if (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or not 0 <= amount <= MAX_UINT64
            or isinstance(block_daa, bool)
            or not isinstance(block_daa, int)
            or not 0 <= block_daa <= MAX_UINT64
            or not isinstance(coinbase, bool)
            or not isinstance(notified, bool)
        ):
            raise InvalidKaspaInputError("prev_snapshot has a malformed outpoint entry")
        if value.get("tx_id", tx_id) != tx_id or value.get("output_index", index) != index:
            raise InvalidKaspaInputError("prev_snapshot outpoint key does not match its entry")
        parsed[key] = _SnapEntry(tx_id, index, amount, block_daa, coinbase, notified)
    if len(parsed) > MAX_SNAPSHOT_OUTPOINTS:
        # Oversized stored snapshots are bounded to the newest window, so they cannot flood utxo.outgoing events.
        keep = _newest_keys(
            {key: (e.block_daa_score, e.tx_id, e.output_index) for key, e in parsed.items()}, MAX_SNAPSHOT_OUTPOINTS
        )
        parsed = {key: entry for key, entry in parsed.items() if key in keep}
    return parsed


def _newest_keys(entries: dict[str, tuple[int, str, int]], limit: int) -> set[str]:
    """Keys of the ``limit`` newest outpoints by (block DAA score desc, tx id asc, output index asc)."""
    ordered = sorted(entries.items(), key=lambda kv: (-kv[1][0], kv[1][1], kv[1][2]))
    return {key for key, _ in ordered[:limit]}


_ITEM_TXID_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")


def _normalize_watch_item(item: KaspaUtxoItem) -> KaspaUtxoItem:
    """Validate a watch item and lowercase its tx id, so snapshot keys always match the stored key format."""
    tx_id = item.tx_id
    if not isinstance(tx_id, str) or not _ITEM_TXID_RE.fullmatch(tx_id):
        raise InvalidKaspaInputError("current_utxos contains an item whose tx_id is not 64 hex characters")
    index = item.output_index
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= MAX_UINT32:
        raise InvalidKaspaInputError("current_utxos contains an item whose output_index is out of range")
    if tx_id == tx_id.lower():
        return item
    return item.model_copy(update={"tx_id": tx_id.lower()})


def diff_address_utxo_snapshot(
    prev_snapshot: dict[str, dict[str, Any]],
    current_utxos: Sequence[KaspaUtxoItem],
    virtual_daa_score: int | None,
    *,
    min_confirmations: int = 10,
) -> tuple[dict[str, dict[str, Any]], list[L1WatchEvent]]:
    """Pure UTXO set diff between ``prev_snapshot`` and the current UTXOs of one address.

    Emits ``utxo.incoming`` for new outpoints, ``utxo.outgoing`` for outpoints that disappeared (spent), and
    ``utxo.confirmed`` once for a tracked outpoint whose ``confirmations_daa >= min_confirmations`` while
    ``confirmed_notified`` is still False. When ``virtual_daa_score`` is None, confirmations are unknown and no
    ``utxo.confirmed`` event is emitted; the stored ``confirmed_notified`` flags are carried over unchanged.

    ``current_utxos``, ``prev_snapshot`` and ``next_snapshot`` are all bounded to the same newest
    ``MAX_SNAPSHOT_OUTPOINTS`` outpoints (newest first by block DAA score, tx id, output index) before diffing, so
    repeated polls of a stable address never emit events. Uppercase hex ``tx_id`` values are lowercased.
    ``prev_snapshot`` is never mutated. Events are deduplicated by ``event_id`` and sorted by (event type order,
    block DAA score, tx id, index).
    """
    min_conf = _bounded_int(min_confirmations, "min_confirmations", minimum=0, maximum=MAX_MIN_CONFIRMATIONS)
    if virtual_daa_score is not None and (
        isinstance(virtual_daa_score, bool)
        or not isinstance(virtual_daa_score, int)
        or not 0 <= virtual_daa_score <= MAX_UINT64
    ):
        raise InvalidKaspaInputError("virtual_daa_score must be a nonnegative integer or None")
    previous = _parse_prev_snapshot(prev_snapshot)
    if isinstance(current_utxos, str | bytes) or not isinstance(current_utxos, Sequence):
        raise InvalidKaspaInputError("current_utxos must be a sequence of KaspaUtxoItem")

    current: dict[str, KaspaUtxoItem] = {}
    for raw_item in current_utxos:
        if not isinstance(raw_item, KaspaUtxoItem):
            raise InvalidKaspaInputError("current_utxos must contain only KaspaUtxoItem values")
        item = _normalize_watch_item(raw_item)
        key = f"{item.tx_id}:{item.output_index}"
        existing = current.get(key)
        if existing is not None and existing != item:
            raise InvalidKaspaInputError("current_utxos repeats an outpoint with conflicting data")
        current[key] = item
    if len(current) > MAX_SNAPSHOT_OUTPOINTS:
        # Bound the current set to the same newest window the snapshot keeps, so a stable address with more than
        # MAX_SNAPSHOT_OUTPOINTS UTXOs produces no events on repeated polls.
        keep = _newest_keys(
            {key: (it.block_daa_score, it.tx_id, it.output_index) for key, it in current.items()},
            MAX_SNAPSHOT_OUTPOINTS,
        )
        current = {key: it for key, it in current.items() if key in keep}

    def confirmations(block_daa: int) -> int | None:
        return None if virtual_daa_score is None else max(0, virtual_daa_score - block_daa)

    events: dict[str, L1WatchEvent] = {}

    def emit(
        event_type: Literal["utxo.incoming", "utxo.outgoing", "utxo.confirmed"],
        tx_id: str,
        output_index: int,
        amount: int,
        block_daa: int,
        coinbase: bool,
    ) -> None:
        event_id = f"{event_type}:{tx_id}:{output_index}"
        events.setdefault(
            event_id,
            L1WatchEvent(
                event_id=event_id,
                event_type=event_type,
                tx_id=tx_id,
                output_index=output_index,
                amount_sompi=amount,
                block_daa_score=block_daa,
                confirmations_daa=confirmations(block_daa),
                virtual_daa_score=virtual_daa_score,
                is_coinbase=coinbase,
            ),
        )

    next_entries: dict[str, _SnapEntry] = {}
    for key, item in current.items():
        prev = previous.get(key)
        conf = confirmations(item.block_daa_score)
        if prev is None:
            emit(
                "utxo.incoming",
                item.tx_id,
                item.output_index,
                item.amount_sompi,
                item.block_daa_score,
                item.is_coinbase,
            )
            notified = False
        else:
            notified = prev.confirmed_notified
        if conf is not None and conf >= min_conf and not notified:
            emit(
                "utxo.confirmed",
                item.tx_id,
                item.output_index,
                item.amount_sompi,
                item.block_daa_score,
                item.is_coinbase,
            )
            notified = True
        next_entries[key] = _SnapEntry(
            item.tx_id, item.output_index, item.amount_sompi, item.block_daa_score, item.is_coinbase, notified
        )
    for key, prev in previous.items():
        if key not in current:
            emit(
                "utxo.outgoing",
                prev.tx_id,
                prev.output_index,
                prev.amount_sompi,
                prev.block_daa_score,
                prev.is_coinbase,
            )

    kept = sorted(next_entries.items(), key=lambda kv: (-kv[1].block_daa_score, kv[1].tx_id, kv[1].output_index))[
        :MAX_SNAPSHOT_OUTPOINTS
    ]
    next_snapshot: dict[str, dict[str, Any]] = {
        key: {
            "tx_id": entry.tx_id,
            "output_index": entry.output_index,
            "amount_sompi": entry.amount_sompi,
            "block_daa_score": entry.block_daa_score,
            "is_coinbase": entry.is_coinbase,
            "confirmed_notified": entry.confirmed_notified,
        }
        for key, entry in sorted(kept, key=lambda kv: kv[0])
    }
    ordered_events = sorted(
        events.values(),
        key=lambda ev: (_EVENT_ORDER[ev.event_type], ev.block_daa_score, ev.tx_id, ev.output_index),
    )
    return next_snapshot, ordered_events
