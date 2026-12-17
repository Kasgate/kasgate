"""Wave 4B (PR-4B-2): atomic 2-output Kaspa L1 settlement verifier for the 3-hash non-custodial stablecoin rail.

The buyer funds a settlement with ONE Kaspa transaction (``buyer_kas_txid``) that must carry, atomically:

* output(s) paying ``swap_deposit_address`` at least ``expected_swap_input_sompi`` (X), and
* output(s) paying ``treasury_address`` at least ``expected_protocol_fee_sompi`` (F, the fee the gateway quoted for
  the settlement; when omitted, the legacy default ``max(ceil(X * 1.5%), 20_000_000)``, the
  ``channels/voucher.py`` / ``covenants/_common.py`` convention). There is no legacy 1.5 % floor on a quoted fee: fee
  schedule v2 quotes (0.75 %, or 0 when waived under 26.67 KAS or on the testnet-10 launch tier) are checked as-is.
  With a quoted F of 0 the settlement is a single-output payment: only the swap deposit output is required and no
  treasury output is expected.

Both sums are read from the SAME transaction record, so a split-tx bypass (swap in tx A, fee in tx B) can never
verify: whichever txid is presented, the other output is missing. ``swap_deposit_address != treasury_address`` is
enforced, so the two output sets are disjoint and one output can never count twice.

Transactions are read through the ``KaspaTxLookup`` protocol, with two adapters:

* ``RestKaspaTxLookup``: the public Kaspa REST indexer (``/transactions/{txid}`` + ``/blocks/{hash}``), which reports
  every output, ``is_accepted`` and the ``accepting_block_hash`` (whose header gives the DAA score).
* ``KaspaEngineTxLookup``: the gateway's own node through ``KaspaEngine.utxos_for_address`` (wRPC). The node has no
  transaction-by-id lookup, so this adapter reads the UTXO index for the two addresses only: acceptance is proven by
  UTXO-index membership (the index only holds outputs of accepted transactions) and no accepting block hash is known.
  The verifier therefore refuses such records unless it was built with ``allow_utxo_index_acceptance=True``.

``KaspaL1SettlementVerifier.verify`` never raises for bad input, bad replies or node trouble: it always returns an
``L1SettlementProof`` whose ``verified`` is True only when every check passed (else ``failure_reason`` says why).
Read-only: nothing here signs, submits or moves funds.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

import httpx
from kaspa import Address, pay_to_address_script

from app.pay_addresses import _engine_network, _parse_script
from app.settlement_verifier._common import (
    KASPA_MAINNET,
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

FEE_PER_MILLE: Final = 15
FEE_DENOMINATOR: Final = 1000
FEE_FLOOR_SOMPI: Final = 20_000_000
# (2**63 - 1 - 999) // 15: the largest swap input whose 'x * 15 + 999' stays inside int64 (== channel.sil MAX_FEE_BASE).
MAX_SWAP_INPUT_SOMPI: Final = ((1 << 63) - 1 - 999) // FEE_PER_MILLE
DEFAULT_TIMEOUT_S: Final = 15.0
DEFAULT_MIN_DAA_DEPTH: Final = 10  # about one second at 10 blocks per second
REST_API_BASE_BY_NETWORK: Final[dict[str, str]] = {
    KASPA_TESTNET_10.network_id: "https://api-tn10.kaspa.org",
    KASPA_MAINNET.network_id: "https://api.kaspa.org",
}
REST_NETWORK_NAME: Final[dict[str, str]] = {
    KASPA_TESTNET_10.network_id: "kaspa-testnet-10",
    KASPA_MAINNET.network_id: "kaspa-mainnet",
}

_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HASH_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_SCRIPT_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


def default_protocol_fee_sompi(swap_input_sompi: int) -> int:
    """The protocol fee for a swap input: ``max(ceil(x * 15 / 1000), 20_000_000)`` sompi, exact integer arithmetic.

    Raises ``SettlementVerificationError`` for a bool / non-int, ``<= 0``, or an input above ``MAX_SWAP_INPUT_SOMPI``
    (where ``x * 15 + 999`` would overflow int64, the bound the on-chain covenants enforce).
    """
    amount = strict_int(swap_input_sompi, "swap_input_sompi", minimum=1, maximum=MAX_SWAP_INPUT_SOMPI)
    return max((amount * FEE_PER_MILLE + FEE_DENOMINATOR - 1) // FEE_DENOMINATOR, FEE_FLOOR_SOMPI)


# ---------------------------------------------------------------------------------------------- data model


@dataclass(frozen=True, slots=True)
class KaspaTxOutput:
    """One output of a looked-up transaction. ``script_public_key`` is the script hex (no version) when known."""

    index: int
    amount_sompi: int
    address: str
    script_public_key: str | None = None
    script_version: int | None = None


@dataclass(frozen=True, slots=True)
class KaspaTxRecord:
    """What a ``KaspaTxLookup`` knows about one transaction.

    ``accepted_via_utxo_index`` marks records whose acceptance is proven only by UTXO-index membership (no accepting
    block hash); ``outputs`` may then be a subset (the outputs paying the queried addresses).
    """

    txid: str
    outputs: tuple[KaspaTxOutput, ...]
    is_accepted: bool
    accepting_block_hash: str | None
    daa_score: int | None
    accepted_via_utxo_index: bool = False


@dataclass(frozen=True, slots=True)
class L1SettlementProof:
    """Result of an atomic 2-output L1 check. ``verified`` is True only when ``failure_reason is None``."""

    buyer_kas_txid: str
    swap_output_sompi: int
    fee_output_sompi: int
    accepting_block_hash: str
    daa_score: int
    verified: bool
    failure_reason: str | None = None

    def raise_for_failure(self) -> L1SettlementProof:
        """Return ``self`` when verified, else raise ``SettlementVerificationError(failure_reason)``."""
        if not self.verified:
            reason = self.failure_reason or "unverified"
            raise SettlementVerificationError(reason, f"Kaspa L1 settlement not verified: {reason}")
        return self


@runtime_checkable
class KaspaTxLookup(Protocol):
    """Read-only transaction source for the L1 verifier (wRPC node, REST indexer, or a test double)."""

    @property
    def network_id(self) -> str:
        """The Kaspa network this lookup reads (``kaspa:testnet-10`` or ``kaspa:mainnet``)."""
        ...

    async def get_transaction(self, txid: str, *, addresses: Sequence[str]) -> KaspaTxRecord | None:
        """The transaction ``txid``, or None when unknown. ``addresses`` are the outputs of interest (a hint for
        lookups, such as the UTXO index, that cannot list every output). Raise on node / indexer trouble."""
        ...

    async def virtual_daa_score(self) -> int:
        """The current virtual DAA score (for confirmation-depth checks). Raise on node / indexer trouble."""
        ...


# ---------------------------------------------------------------------------------------------- adapters


def _reply_int(value: object, field: str, maximum: int = MAX_UINT64) -> int:
    """A strict non-negative int from a node / indexer reply; anything else is ``malformed_reply``."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise SettlementVerificationError("malformed_reply", f"{field} is malformed")
    return value


def _utxo_section(entry: object, outer: str) -> dict[str, Any]:
    section = entry.get(outer) if isinstance(entry, dict) else None
    if not isinstance(section, dict):
        raise SettlementVerificationError("malformed_reply", f"a UTXO entry has no {outer}")
    return section


class KaspaEngineTxLookup:
    """``KaspaTxLookup`` over the gateway's ``KaspaEngine`` (wRPC, UTXO index). Read-only.

    The engine's configured network must equal ``network`` (checked on every call; unknown counts as a mismatch).
    Records are marked ``accepted_via_utxo_index`` and only carry outputs paying the requested addresses that are
    still unspent, so verify at confirmation time, before any sweep of the deposit address.
    """

    def __init__(self, engine: Any, *, network: object = KASPA_TESTNET_10.network_id) -> None:
        self._engine = engine
        self._network = resolve_kaspa_network(network)

    @property
    def network_id(self) -> str:
        return self._network.network_id

    def _check_engine_network(self) -> None:
        if _engine_network(self._engine) != self._network.network_id:
            raise SettlementVerificationError("network_mismatch", "the Kaspa engine runs on another network")

    async def get_transaction(self, txid: str, *, addresses: Sequence[str]) -> KaspaTxRecord | None:
        self._check_engine_network()
        outputs: dict[int, KaspaTxOutput] = {}
        scores: set[int] = set()
        for address in dict.fromkeys(addresses):
            entries = await self._engine.utxos_for_address(address)
            if not isinstance(entries, list):
                raise SettlementVerificationError("malformed_reply", "the node returned no UTXO list")
            for entry in entries:
                outpoint = _utxo_section(entry, "outpoint")
                entry_txid = outpoint.get("transactionId")
                if not isinstance(entry_txid, str) or entry_txid.lower() != txid:
                    continue
                utxo = _utxo_section(entry, "utxoEntry")
                index = _reply_int(outpoint.get("index"), "index", 0xFFFFFFFF)
                amount = _reply_int(utxo.get("amount"), "amount")
                script = _parse_script(utxo.get("scriptPublicKey"))
                if script is None:
                    raise SettlementVerificationError("malformed_reply", "a UTXO script public key is malformed")
                raw_score = utxo.get("blockDaaScore", utxo.get("block_daa_score"))
                if raw_score is not None:
                    scores.add(u64_from_reply(raw_score, "blockDaaScore"))
                output = KaspaTxOutput(
                    index=index,
                    amount_sompi=amount,
                    address=address,
                    script_public_key=script[1],
                    script_version=script[0],
                )
                previous = outputs.get(index)
                if previous is not None and previous != output:
                    raise SettlementVerificationError("malformed_reply", "the node reported one outpoint twice")
                outputs[index] = output
        if not outputs:
            return None
        if len(scores) > 1:
            raise SettlementVerificationError("malformed_reply", "outputs of one transaction disagree on DAA score")
        return KaspaTxRecord(
            txid=txid,
            outputs=tuple(outputs[index] for index in sorted(outputs)),
            is_accepted=True,
            accepting_block_hash=None,
            daa_score=next(iter(scores)) if scores else None,
            accepted_via_utxo_index=True,
        )

    async def virtual_daa_score(self) -> int:
        self._check_engine_network()
        return u64_from_reply(await self._engine.virtual_daa_score(), "virtualDaaScore")


class RestKaspaTxLookup:
    """``KaspaTxLookup`` over the public Kaspa REST indexer (read-only GETs with strict timeouts).

    ``client`` is an injectable ``httpx.AsyncClient`` (tests pass one built on ``httpx.MockTransport``); without one
    a short-lived client is opened per call. The indexer's ``networkName`` must match ``network``.
    """

    def __init__(
        self,
        *,
        network: object = KASPA_TESTNET_10.network_id,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._network = resolve_kaspa_network(network)
        self._base_url = validate_endpoint_url(
            base_url or REST_API_BASE_BY_NETWORK[self._network.network_id], allow_query=False
        ).rstrip("/")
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
            label="Kaspa indexer",
            unavailable_code="lookup_unavailable",
            params=params,
            allow_404=True,
        )

    async def _blockdag(self) -> dict[str, Any]:
        status, body = await self._get("/info/blockdag")
        if status != 200 or not isinstance(body, dict):
            raise SettlementVerificationError("malformed_reply", "Kaspa indexer returned no blockdag info")
        if body.get("networkName") != REST_NETWORK_NAME[self._network.network_id]:
            raise SettlementVerificationError("network_mismatch", "the Kaspa indexer serves another network")
        self._network_checked = True
        return body

    async def get_transaction(self, txid: str, *, addresses: Sequence[str]) -> KaspaTxRecord | None:
        if not _TXID_RE.fullmatch(txid):
            raise SettlementVerificationError("invalid_txid", "txid must be 64 lowercase hex characters")
        if not self._network_checked:
            await self._blockdag()
        status, body = await self._get(
            f"/transactions/{txid}", {"inputs": "false", "outputs": "true", "resolve_previous_outpoints": "no"}
        )
        if status == 404:
            return None
        if not isinstance(body, dict):
            raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction is not an object")
        reported = body.get("transaction_id")
        if not isinstance(reported, str) or reported.lower() != txid:
            raise SettlementVerificationError("txid_mismatch", "Kaspa indexer returned another transaction")
        raw_outputs = body.get("outputs")
        if not isinstance(raw_outputs, list):
            raise SettlementVerificationError("malformed_reply", "Kaspa indexer transaction has no outputs")
        outputs: list[KaspaTxOutput] = []
        for position, raw in enumerate(raw_outputs):
            if not isinstance(raw, dict):
                raise SettlementVerificationError("malformed_reply", "a Kaspa indexer output is not an object")
            index = _reply_int(raw.get("index", position), "index", 0xFFFFFFFF)
            amount = u64_from_reply(raw.get("amount"), "amount")
            address = raw.get("script_public_key_address")
            script = raw.get("script_public_key")
            if not isinstance(address, str):
                address = ""
            if script is not None and (not isinstance(script, str) or not _SCRIPT_RE.fullmatch(script)):
                raise SettlementVerificationError("malformed_reply", "a Kaspa indexer output script is malformed")
            outputs.append(
                KaspaTxOutput(
                    index=index,
                    amount_sompi=amount,
                    address=address,
                    script_public_key=script.lower() if isinstance(script, str) else None,
                    script_version=None,
                )
            )
        is_accepted = body.get("is_accepted") is True
        block_hash = body.get("accepting_block_hash")
        accepting = block_hash.lower() if isinstance(block_hash, str) and _HASH_RE.fullmatch(block_hash) else None
        daa_score: int | None = None
        if is_accepted and accepting is not None:
            status, block = await self._get(f"/blocks/{accepting}", {"includeTransactions": "false"})
            if status != 200 or not isinstance(block, dict) or not isinstance(block.get("header"), dict):
                raise SettlementVerificationError("malformed_reply", "Kaspa indexer has no accepting block header")
            verbose = block.get("verboseData")
            if isinstance(verbose, dict) and verbose.get("hash") not in (None, accepting):
                raise SettlementVerificationError("malformed_reply", "Kaspa indexer returned another block")
            daa_score = u64_from_reply(block["header"].get("daaScore"), "daaScore")
        return KaspaTxRecord(
            txid=txid,
            outputs=tuple(outputs),
            is_accepted=is_accepted,
            accepting_block_hash=accepting,
            daa_score=daa_score,
        )

    async def virtual_daa_score(self) -> int:
        return u64_from_reply((await self._blockdag()).get("virtualDaaScore"), "virtualDaaScore")


# ---------------------------------------------------------------------------------------------- verifier


def _expected_script(address: str) -> tuple[int, str]:
    script = pay_to_address_script(Address(address))
    return int(script.version), str(script.script).lower()


def _echo_txid(value: object) -> str:
    return value if isinstance(value, str) and _TXID_RE.fullmatch(value) else ""


class KaspaL1SettlementVerifier:
    """Verifies the atomic 2-output Kaspa L1 leg of a settlement. See the module docstring."""

    def __init__(
        self,
        lookup: KaspaTxLookup,
        *,
        network: object = KASPA_TESTNET_10.network_id,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        allow_utxo_index_acceptance: bool = False,
    ) -> None:
        if not isinstance(lookup, KaspaTxLookup):
            raise SettlementVerificationError("invalid_lookup", "lookup must implement KaspaTxLookup")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float) or not 0 < timeout_s <= 300:
            raise SettlementVerificationError("invalid_timeout", "timeout_s must be in (0, 300]")
        if not isinstance(allow_utxo_index_acceptance, bool):
            raise SettlementVerificationError("invalid_config", "allow_utxo_index_acceptance must be a bool")
        self._lookup = lookup
        self._network: KaspaNetwork = resolve_kaspa_network(network)
        self._timeout = float(timeout_s)
        self._allow_utxo_index = allow_utxo_index_acceptance

    @property
    def network_id(self) -> str:
        return self._network.network_id

    async def verify(
        self,
        *,
        buyer_kas_txid: str,
        swap_deposit_address: str,
        treasury_address: str,
        expected_swap_input_sompi: int,
        expected_protocol_fee_sompi: int | None = None,
        min_daa_score: int | None = None,
        min_daa_depth: int = DEFAULT_MIN_DAA_DEPTH,
        current_daa_score: int | None = None,
    ) -> L1SettlementProof:
        """Check ``buyer_kas_txid`` atomically pays X to the swap deposit and F to the treasury. Never raises."""
        txid = _echo_txid(buyer_kas_txid)
        swap_paid = 0
        fee_paid = 0
        block_hash = ""
        daa = 0

        def fail(reason: str) -> L1SettlementProof:
            return L1SettlementProof(
                buyer_kas_txid=txid,
                swap_output_sompi=swap_paid,
                fee_output_sompi=fee_paid,
                accepting_block_hash=block_hash,
                daa_score=daa,
                verified=False,
                failure_reason=reason,
            )

        # ---- inputs (pure)
        if not txid:
            return fail("invalid_txid")
        try:
            deposit = validate_kaspa_address(swap_deposit_address, self._network, "swap_deposit_address")
            treasury = validate_kaspa_address(treasury_address, self._network, "treasury_address")
            if deposit == treasury:
                return fail("deposit_equals_treasury")
            swap_expected = strict_int(
                expected_swap_input_sompi, "expected_swap_input_sompi", minimum=1, maximum=MAX_SWAP_INPUT_SOMPI
            )
            if expected_protocol_fee_sompi is None:
                fee_expected = default_protocol_fee_sompi(swap_expected)
            else:
                # The quoted fee as-is (fee schedule v2), including 0: no legacy 1.5 % floor.
                fee_expected = strict_int(expected_protocol_fee_sompi, "expected_protocol_fee_sompi", minimum=0)
            min_score = None if min_daa_score is None else strict_int(min_daa_score, "min_daa_score")
            depth = strict_int(min_daa_depth, "min_daa_depth")
            known_current = None if current_daa_score is None else strict_int(current_daa_score, "current_daa_score")
            deposit_script = _expected_script(deposit)
            treasury_script = _expected_script(treasury)
        except SettlementVerificationError as exc:
            return fail(exc.code)
        except Exception:
            return fail("invalid_address")

        # ---- lookup (network-bound, time-bounded)
        try:
            lookup_network = resolve_kaspa_network(self._lookup.network_id)
        except Exception:
            return fail("network_mismatch")
        if lookup_network != self._network:
            return fail("network_mismatch")
        try:
            record = await asyncio.wait_for(
                self._lookup.get_transaction(txid, addresses=(deposit, treasury)), timeout=self._timeout
            )
        except TimeoutError:
            return fail("lookup_timeout")
        except SettlementVerificationError as exc:
            return fail(exc.code)
        except Exception:
            return fail("lookup_unavailable")
        if record is None:
            return fail("tx_not_found")
        if not isinstance(record, KaspaTxRecord):
            return fail("malformed_reply")
        if record.txid != txid:
            return fail("txid_mismatch")

        # ---- acceptance / finality
        if record.is_accepted is not True:
            return fail("tx_not_accepted")
        accepting = record.accepting_block_hash
        if isinstance(accepting, str) and _TXID_RE.fullmatch(accepting):
            block_hash = accepting
        elif accepting is None and record.accepted_via_utxo_index is True:
            if not self._allow_utxo_index:
                return fail("missing_accepting_block_hash")
        else:
            return fail("missing_accepting_block_hash")
        try:
            if record.daa_score is None:
                return fail("missing_daa_score")
            daa = u64_from_reply(record.daa_score, "daa_score")
        except SettlementVerificationError:
            return fail("malformed_reply")
        if min_score is not None and daa < min_score:
            return fail("daa_score_too_low")
        if depth > 0:
            if known_current is not None:
                current = known_current
            else:
                try:
                    raw_current = await asyncio.wait_for(self._lookup.virtual_daa_score(), timeout=self._timeout)
                except TimeoutError:
                    return fail("lookup_timeout")
                except SettlementVerificationError as exc:
                    return fail(exc.code)
                except Exception:
                    return fail("lookup_unavailable")
                if raw_current is None:
                    return fail("missing_current_daa_score")
                try:
                    current = u64_from_reply(raw_current, "virtualDaaScore")
                except SettlementVerificationError:
                    return fail("malformed_reply")
            if current < daa:
                return fail("daa_score_ahead_of_virtual")
            if current - daa < depth:
                return fail("insufficient_confirmations")

        # ---- outputs of the SINGLE transaction
        if not isinstance(record.outputs, tuple) or not record.outputs:
            return fail("missing_outputs")
        seen: set[int] = set()
        swap_total = 0
        fee_total = 0
        swap_count = 0
        fee_count = 0
        for output in record.outputs:
            if not isinstance(output, KaspaTxOutput):
                return fail("malformed_reply")
            amount = output.amount_sompi
            index = output.index
            if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= MAX_UINT64:
                return fail("malformed_reply")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index in seen:
                return fail("malformed_reply")
            seen.add(index)
            for expected_address, expected_script, is_swap in (
                (deposit, deposit_script, True),
                (treasury, treasury_script, False),
            ):
                address_match = output.address == expected_address
                if output.script_public_key is not None:
                    version_ok = output.script_version is None or output.script_version == expected_script[0]
                    script_match = version_ok and output.script_public_key.lower() == expected_script[1]
                    if script_match != address_match:
                        return fail("inconsistent_output")
                if not address_match:
                    continue
                if is_swap:
                    swap_total += amount
                    swap_count += 1
                else:
                    fee_total += amount
                    fee_count += 1
        swap_paid, fee_paid = min(swap_total, MAX_UINT64), min(fee_total, MAX_UINT64)
        if swap_count == 0:
            return fail("missing_swap_output")
        if fee_expected > 0 and fee_count == 0:
            return fail("missing_fee_output")
        if swap_total < swap_expected:
            return fail("underpaid_swap_output")
        if fee_expected > 0 and fee_total < fee_expected:
            return fail("underpaid_fee_output")
        return L1SettlementProof(
            buyer_kas_txid=txid,
            swap_output_sompi=swap_paid,
            fee_output_sompi=fee_paid,
            accepting_block_hash=block_hash,
            daa_score=daa,
            verified=True,
            failure_reason=None,
        )


async def verify_atomic_l1_settlement(
    lookup: KaspaTxLookup,
    *,
    buyer_kas_txid: str,
    swap_deposit_address: str,
    treasury_address: str,
    expected_swap_input_sompi: int,
    expected_protocol_fee_sompi: int | None = None,
    network: object = KASPA_TESTNET_10.network_id,
    min_daa_score: int | None = None,
    min_daa_depth: int = DEFAULT_MIN_DAA_DEPTH,
    current_daa_score: int | None = None,
    allow_utxo_index_acceptance: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> L1SettlementProof:
    """One-shot functional form of ``KaspaL1SettlementVerifier(...).verify(...)``. Never raises for bad input."""
    try:
        verifier = KaspaL1SettlementVerifier(
            lookup, network=network, timeout_s=timeout_s, allow_utxo_index_acceptance=allow_utxo_index_acceptance
        )
    except SettlementVerificationError as exc:
        return L1SettlementProof(
            buyer_kas_txid=_echo_txid(buyer_kas_txid),
            swap_output_sompi=0,
            fee_output_sompi=0,
            accepting_block_hash="",
            daa_score=0,
            verified=False,
            failure_reason=exc.code,
        )
    return await verifier.verify(
        buyer_kas_txid=buyer_kas_txid,
        swap_deposit_address=swap_deposit_address,
        treasury_address=treasury_address,
        expected_swap_input_sompi=expected_swap_input_sompi,
        expected_protocol_fee_sompi=expected_protocol_fee_sompi,
        min_daa_score=min_daa_score,
        min_daa_depth=min_daa_depth,
        current_daa_score=current_daa_score,
    )
