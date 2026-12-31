"""Kaspa RPC connection manager and dual-output UTXO payment verification engine (CONTRACT v2 / v2.1).

Pipeline used by the proxy, see ``KaspaEngine`` for signatures:

1. ``verify(signature, required)``: PURE and network-free. Safe to call before the replay lock.
2. ``await resolve_inputs(signature, tx)``: fetches every input's real UTXO entry from the node.
3. ``await settle(tx, verified, required)``: submits, then waits for finality per ``settings.settlement_mode``.

``verify_and_submit(signature, required)`` runs all three in order.

k402 ``kaspa-utxo`` (CONTRACT v2.9): ``await verify_k402(tx_id, offer)`` looks up a transaction the payer already
submitted and applies the same exact two-output rule (see ``check_k402_outputs``), without the payload or payerProof.

Verification contract (see docs/CONTRACTS.md):

* ``signature.nonce == required.nonce`` and ``tx.payload == schemas.payment_payload(nonce)``
  (``b"kasgate:v1:" + 32 hex``). The payload is covered by the transaction id, so it cannot be swapped.
* ``outputs[0]`` pays ``required.payTo`` EXACTLY ``required.merchant_amount_sompi``.
* ``outputs[1]`` pays ``required.platformFee.feeTo`` EXACTLY ``required.fee_amount_sompi``, and that fee is at least
  ``max(ceil(total * 100 / 10_000), MIN_OUTPUT_SOMPI)`` (CONTRACT v2.1).
* ``outputs[2:]`` are change only and are never counted towards the payment.

Error-code decisions:

* ``wrong_network``       network mismatch or an address prefix that does not belong to the network.
* ``invalid_payment_header`` malformed JSON/transaction, txId mismatch, nonce or payload mismatch, payer address not
                          P2PK Schnorr or not an input owner, payerProof invalid (CONTRACT v2.6), input UTXO
                          missing on the node or different from the embedded entry.
* ``underpaid``           ``outputs[0]`` pays the right script but strictly less than the merchant amount, or the
                          merchant output is below ``2 * MIN_OUTPUT_SOMPI`` (CONTRACT v2.3).
* ``invalid_fee_split``   missing ``outputs[1]``, wrong script, swapped order, ANY fee value other than the
                          exact fee (1 sompi short or over), or a merchant value above the exact amount.
* ``tx_rejected``         storage mass above the standard maximum, outputs above inputs, node rejection.
* ``rpc_unavailable``     the node is unreachable, timed out, or the tx was not accepted by the virtual chain within
                          ``settlement_timeout_seconds`` (``RpcUnavailableError``, ``retryable=True``). Re-submitting
                          the same transaction is idempotent.

Finality (``settings.settlement_mode``):

* ``accepted`` (default): the sink hash is read BEFORE submission, then ``get_virtual_chain_from_block(startHash=sink,
  includeAcceptedTransactionIds=True)`` is polled until the txId appears in an accepting chain block. Each poll is the
  full diff from the start hash, so a re-org that removes the accepting block also removes the txId from the result.
* ``mempool``: success once the node accepts the transaction into its mempool (testnet demos only).

A node reply of "already in the mempool" or "already accepted" for the SAME txId is success only because the payload
nonce was re-checked against ``required.nonce`` immediately before submission.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import os
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol, TypeVar

import httpx
from kaspa import (
    Address,
    NetworkId,
    PublicKey,
    Resolver,
    RpcClient,
    ScriptPublicKey,
    Transaction,
    address_from_script_public_key,
    calculate_storage_mass,
    calculate_transaction_mass,
    maximum_standard_transaction_mass,
    pay_to_address_script,
    verify_message,
)

from app.channels.chain import find_utxo
from app.config import (
    BPS_DENOMINATOR,
    NETWORK_ADDRESS_PREFIX,
    PLATFORM_FEE_BPS,
    Settings,
    get_settings,
    redact_rpc_url,
)
from app.exact_v2 import ExactV2Verification, verify_exact_v2
from app.fees import X402_FEE_BPS_V2
from app.kaspa_types import TX_ID_RE
from app.payments import PaymentVerificationError as PaymentVerificationError
from app.payments import PayoutSighting
from app.payments import RpcUnavailableError as RpcUnavailableError
from app.payments import VerifiedPayment as VerifiedPayment
from app.schemas import (
    K402UtxoOffer,
    PaymentRequired,
    PaymentSignature,
    k402_network_label,
    payer_proof_message,
    payment_payload,
    refund_payout_payload,
)
from app.x402_v2 import ExactV2PaymentPayload, ExactV2Requirements

logger = logging.getLogger("kasgate.kaspa_engine")

NETWORK_ID_BY_CONFIG: Final[dict[str, str]] = {
    "kaspa:testnet-10": "testnet-10",
    "kaspa:mainnet": "mainnet",
}
NETWORK_TYPE_BY_CONFIG: Final[dict[str, str]] = {
    "kaspa:testnet-10": "testnet",
    "kaspa:mainnet": "mainnet",
}

NATIVE_SUBNETWORK_ID: Final[str] = "0" * 40
NETWORK_ID_PREFIX: Final[str] = "kaspa:"
TX_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
HEX_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?:[0-9a-f]{2})*")
P2PK_SCHNORR_SCRIPT: Final[re.Pattern[str]] = re.compile(r"20([0-9a-f]{64})ac")
PAYER_PROOF_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{128}")
ALREADY_ACCEPTED_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"already been accepted|already accepted|was accepted by the consensus", re.IGNORECASE
)
DUPLICATE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"already in the mempool|already in mempool|already exists in the mempool|" + ALREADY_ACCEPTED_PATTERN.pattern,
    re.IGNORECASE,
)
TRANSPORT_MARKERS: Final[tuple[str, ...]] = (
    "websocket",
    "not connected",
    "disconnected",
    "connection",
    "timed out",
    "timeout",
    "channel closed",
    "broken pipe",
    "eof",
)

DEFAULT_BACKOFF_INITIAL_SECONDS: Final[float] = 1.0
DEFAULT_BACKOFF_MAX_SECONDS: Final[float] = 30.0
DEFAULT_ACCEPTANCE_POLL_SECONDS: Final[float] = 0.5
HEALTH_POLL_SECONDS: Final[float] = 5.0
CONNECT_ATTEMPTS: Final[int] = 3
SAME_NODE_RETRY_WINDOW_SECONDS: Final[float] = 60.0
DEFAULT_QUORUM_POLL_SECONDS: Final[float] = 0.5
FORCE_CLOSE_TIMEOUT_SECONDS: Final[float] = 1.0


def _consume_close_result(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


SERVED_NODES: ContextVar[set[int] | None] = ContextVar("kasgate_served_nodes", default=None)
"""Per-task set of pinned node indexes that served the current payment's node calls (None = no payment in flight).

Each payment verification starts a fresh set; every successful node call in it records the node that answered, and the
2-node confirmation then asks only nodes outside that set, so no node can confirm its own answer."""
# CONTRACT v2.3: payments drawing from more than 16 payer addresses' UTXOs are rejected (invalid_payment_header).
MAX_LOOKUP_ADDRESSES: Final[int] = 16

T = TypeVar("T")
ScriptKey = tuple[int, str]
Outpoint = tuple[str, int]


@dataclass(frozen=True)
class NodeInputs:
    """Input UTXO entries as reported by the node, in transaction input order."""

    values: tuple[int, ...]
    scripts: tuple[ScriptKey, ...]
    storage_mass: int


class RpcClientProtocol(Protocol):
    @property
    def is_connected(self) -> bool: ...

    async def connect(
        self,
        block_async_connect: bool | None = None,
        strategy: str | None = None,
        url: str | None = None,
        timeout_duration: int | None = None,
        retry_interval: int | None = None,
    ) -> None: ...

    async def disconnect(self) -> None: ...

    async def submit_transaction(self, request: dict[str, Any]) -> Any: ...

    async def get_sink(self, request: dict[str, Any] | None = None) -> Any: ...

    async def get_virtual_chain_from_block(self, request: dict[str, Any]) -> Any: ...

    async def get_utxos_by_addresses(self, request: dict[str, Any]) -> Any: ...

    async def get_mempool_entries_by_addresses(self, request: dict[str, Any]) -> Any: ...

    async def get_block_dag_info(self, request: dict[str, Any] | None = None) -> Any: ...

    async def get_coin_supply(self, request: dict[str, Any] | None = None) -> Any: ...

    async def estimate_network_hashes_per_second(self, request: dict[str, Any]) -> Any: ...

    async def get_balance_by_address(self, request: dict[str, Any]) -> Any: ...


RpcClientFactory = Callable[[], RpcClientProtocol]


def network_id_for(network: str) -> str:
    try:
        return NETWORK_ID_BY_CONFIG[network]
    except KeyError as exc:
        raise ValueError(f"unsupported Kaspa network: {network}") from exc


def normalize_node_network_id(value: object) -> str | None:
    """``networkId`` as a node reports it (``get_server_info``), normalised: lowercase, no ``kaspa:`` prefix.

    ``"testnet-10"`` / ``"kaspa:testnet-10"`` -> ``"testnet-10"``, ``"mainnet"`` / ``"kaspa:mainnet"`` -> ``"mainnet"``.
    None for anything that is not a non-empty string.
    """
    if not isinstance(value, str):
        return None
    network = value.strip().lower()
    network = network.removeprefix(NETWORK_ID_PREFIX)
    return network or None


class NodeNetworkMismatchError(RpcUnavailableError):
    """The connected node serves another network than ``KASPA_NETWORK``; the connection is refused and dropped.

    A mainnet gateway must never talk to a testnet-10 node or vice versa. ``code`` stays ``rpc_unavailable`` so
    every caller fails closed exactly as if the node were down.
    """


class NodeNoUtxoIndexError(RpcUnavailableError):
    """The connected node does not run `--utxoindex` (`hasUtxoIndex` is not exactly True); refused and dropped.

    Without the UTXO index every UTXO / balance lookup would be empty or wrong, so the gateway never uses such a node.
    """


class NodeNotSyncedError(RpcUnavailableError):
    """The node is connected but `isSynced` is not exactly True: payment, UTXO and chain calls fail closed.

    The connection is kept open (so `/healthz` shows `kaspa_rpc: true`, `node_synced: false`, `degraded`) and the
    state is re-checked on every call and by the supervisor poll until the node reports synced.
    """


NODE_REFUSALS: Final = (NodeNetworkMismatchError, NodeNoUtxoIndexError)
"""Handshake failures that refuse and drop the connection (an unsynced node is kept but gated instead)."""


def describe_rpc_error(exc: BaseException) -> str:
    """Error type and message for logs; timeouts carry an empty message, so the type keeps the cause visible."""
    message = getattr(exc, "message", None) or str(exc)
    name = type(exc).__name__
    return f"{name}: {message}" if message else name
MAX_DAA_SCORE: Final = 2**63 - 1


def rpc_url_for(settings: Settings) -> str | None:
    """``KASPA_RPC_URL`` stripped; None (use the public Resolver) when unset, empty or whitespace only."""
    url = (settings.kaspa_rpc_url or "").strip()
    return url or None


def rpc_urls_for(settings: Settings) -> tuple[str, ...]:
    """Pinned wRPC URLs in failover order (KASPA_RPC_URL, then KASPA_RPC_FALLBACK_URLS); () = the public Resolver."""
    return tuple(settings.rpc_urls)


class QuorumUnconfirmedError(RpcUnavailableError):
    """No independent second pinned node confirmed the payment (yet): it is NOT marked paid. Retryable (503)."""


class QuorumDisagreementError(PaymentVerificationError):
    """An independent pinned node reports different outputs for the transaction than the node that verified it.

    Definitive and NOT retryable ("quorum_disagreement"): callers answer 409 and never mark the payment paid.
    """

    retryable: bool = False

    def __init__(self, message: str) -> None:
        super().__init__("quorum_disagreement", message)


def _script_key(address: str, *, what: str, code: str) -> ScriptKey:
    """Locking script of ``address`` as a comparable ``(version, script_hex)`` pair."""
    try:
        script = pay_to_address_script(Address(address))
    except Exception as exc:
        raise PaymentVerificationError(code, f"{what} is not a valid Kaspa address") from exc
    return int(script.version), str(script.script).lower()


def parse_script_key(value: object) -> ScriptKey | None:
    """Normalise a script public key from any wire form into ``(version, script_hex)``.

    Accepts ``{"version": int, "script": hex}`` (``Transaction.to_dict``), the RPC hex string with a 2-byte big-endian
    version prefix (``"0000" + script``, as returned by ``get_utxos_by_addresses`` and mempool entries) or an SDK
    ``ScriptPublicKey``. Returns None for anything else.
    """
    if isinstance(value, ScriptPublicKey):
        return int(value.version), str(value.script).lower()
    if isinstance(value, dict):
        version = value.get("version", 0)
        script = value.get("script")
        if isinstance(version, bool) or not isinstance(version, int) or not isinstance(script, str):
            return None
        script = script.lower()
        return (version, script) if script and HEX_PATTERN.fullmatch(script) else None
    if isinstance(value, str):
        lowered = value.lower()
        if len(lowered) <= 4 or not HEX_PATTERN.fullmatch(lowered):
            return None
        return int(lowered[:4], 16), lowered[4:]
    return None


def _has_prefix(address: str, prefix: str) -> bool:
    return address.strip().lower().startswith(f"{prefix}:")


def minimum_fee_sompi(total_sompi: int, min_output_sompi: int, fee_bps: int = PLATFORM_FEE_BPS) -> int:
    """CONTRACT v2.1 floor for Output 1: ``max(ceil(total * fee_bps / 10_000), MIN_OUTPUT_SOMPI)``.

    ``fee_bps`` is the challenge's fee-version rate: 150 (legacy v1, the default) or 100 (fee version 2).
    """
    percentage = -(-total_sompi * fee_bps // BPS_DENOMINATOR)
    return max(percentage, min_output_sompi)


OutputMap = dict[int, tuple[int, ScriptKey]]


def check_k402_outputs(tx_id: str, outputs: OutputMap, offer: K402UtxoOffer, min_output_sompi: int) -> VerifiedPayment:
    """CONTRACT v2.9 (k402 ``kaspa-utxo``): output 0 pays the merchant EXACTLY, output 1 pays the treasury EXACTLY.

    ``outputs`` maps output index -> ``(value, script)`` for every output of ``tx_id`` that is known: the whole
    transaction (mempool) or only the still-unspent outputs paying the merchant or the treasury (UTXO index). The
    check is by index AND by locking script: an output paying the treasury or the merchant at any other index (a
    reordered ``create_transactions`` result, a swap) is ``invalid_fee_split``. There is no payload or payerProof
    check here; unmodified k402 clients send an empty payload.
    """
    merchant_script = _script_key(offer.pay_to, what="pay_to", code="invalid_fee_split")
    fee_script = _script_key(offer.facilitator_fee.to, what="facilitator_fee.to", code="invalid_fee_split")
    if merchant_script == fee_script:
        raise PaymentVerificationError("invalid_fee_split", "the merchant and treasury outputs must be different")
    expected_merchant, expected_fee = offer.merchant_sompi, offer.fee_sompi

    def indices(script: ScriptKey) -> list[int]:
        return sorted(index for index, (_, out_script) in outputs.items() if out_script == script)

    merchant_at, fee_at = indices(merchant_script), indices(fee_script)
    fee_out = outputs.get(1)
    if fee_out is None or fee_out[1] != fee_script:
        if fee_at:
            raise PaymentVerificationError(
                "invalid_fee_split", f"the treasury output must be output 1, found at output {fee_at[0]}"
            )
        raise PaymentVerificationError("invalid_fee_split", "output 1 must pay the KasGate treasury address")
    merchant_out = outputs.get(0)
    if merchant_out is None or merchant_out[1] != merchant_script:
        if merchant_at:
            raise PaymentVerificationError(
                "invalid_fee_split", f"the merchant output must be output 0, found at output {merchant_at[0]}"
            )
        raise PaymentVerificationError("invalid_fee_split", "output 0 must pay the merchant address")
    fee_value, merchant_value = fee_out[0], merchant_out[0]
    if fee_value != expected_fee:
        raise PaymentVerificationError(
            "invalid_fee_split", f"treasury output must be exactly {expected_fee} sompi, got {fee_value}"
        )
    if merchant_value < expected_merchant:
        raise PaymentVerificationError(
            "underpaid", f"merchant output is {expected_merchant - merchant_value} sompi short of {expected_merchant}"
        )
    if merchant_value != expected_merchant:
        raise PaymentVerificationError(
            "invalid_fee_split", f"merchant output must be exactly {expected_merchant} sompi, got {merchant_value}"
        )
    total = merchant_value + fee_value
    # The offer's exact fee was checked above; this floor uses the lowest live rate (fee version 2, 1.0 %).
    minimum_fee = minimum_fee_sompi(total, min_output_sompi, X402_FEE_BPS_V2)
    if fee_value < minimum_fee:
        raise PaymentVerificationError(
            "invalid_fee_split",
            f"treasury output {fee_value} is below max(ceil(1.0%), MIN_OUTPUT_SOMPI) of the total ({minimum_fee})",
        )
    if merchant_value < 2 * min_output_sompi:
        raise PaymentVerificationError(
            "underpaid", f"merchant output {merchant_value} is below 2*MIN_OUTPUT_SOMPI ({2 * min_output_sompi})"
        )
    return VerifiedPayment(
        tx_id=tx_id, payer_address=None, total_sompi=total, merchant_sompi=merchant_value, fee_sompi=fee_value
    )


def check_payout_outputs(tx_id: str, outputs: OutputMap, to_address: str, amount_sompi: int) -> int:
    """CONTRACT v2.13: a refund payout must have an output paying ``to_address`` EXACTLY ``amount_sompi``.

    ``outputs`` maps output index -> ``(value, script)`` (the whole transaction, or only its unspent outputs to
    ``to_address``). A refund payout is an ordinary merchant -> buyer payment: no treasury output, no platform fee.
    The exact amount is what ties a txid to one refund request (a merchant cannot pass off an unrelated payment that
    happens to reach the same address). Returns the matching output index.
    """
    script = _script_key(to_address, what="payout address", code="invalid_payout")
    paying = sorted(index for index, (_, out_script) in outputs.items() if out_script == script)
    if not paying:
        raise PaymentVerificationError("invalid_payout", f"transaction {tx_id} has no output to the buyer's address")
    for index in paying:
        if outputs[index][0] == amount_sompi:
            return index
    values = ", ".join(str(outputs[index][0]) for index in paying)
    raise PaymentVerificationError(
        "invalid_payout", f"no output of {tx_id} pays the buyer exactly {amount_sompi} sompi (found {values})"
    )


def _utxo_daa_score(utxo: dict[str, Any]) -> int | None:
    """The accepting block's DAA score, or None when the node omitted it (the output still counts)."""
    raw = utxo.get("blockDaaScore")
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise PaymentVerificationError("invalid_payment_header", "a UTXO DAA score is malformed in the node's reply")
    if isinstance(raw, int):
        if raw < 0:
            raise PaymentVerificationError(
                "invalid_payment_header", "a UTXO DAA score is malformed in the node's reply"
            )
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    raise PaymentVerificationError("invalid_payment_header", "a UTXO DAA score is malformed in the node's reply")


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


KASPA_REST_URL_BY_NETWORK: Final[dict[str, str]] = {
    "kaspa:testnet-10": "https://api-tn10.kaspa.org",
    "kaspa:mainnet": "https://api.kaspa.org",
}


class KaspaEngine:
    """Owns the RPC connection and turns a PAYMENT-SIGNATURE into a settled payment.

    Public API (all raise ``PaymentVerificationError``; node problems raise its subclass ``RpcUnavailableError``):

    * ``verify(signature, required) -> tuple[VerifiedPayment, Transaction]``: pure, network-free.
    * ``async resolve_inputs(signature, tx) -> NodeInputs``: node UTXO lookup, payer attribution, mass on node values.
    * ``async settle(tx, verified, required) -> VerifiedPayment``: submit, then finality per ``settlement_mode``.
    * ``async verify_and_submit(signature, required) -> VerifiedPayment``: the three steps above in order.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: RpcClientFactory | None = None,
        connect_timeout_seconds: float | None = None,
        rpc_timeout_seconds: float | None = None,
        backoff_initial_seconds: float = DEFAULT_BACKOFF_INITIAL_SECONDS,
        backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
        acceptance_poll_seconds: float = DEFAULT_ACCEPTANCE_POLL_SECONDS,
        url_client_factory: Callable[[str], RpcClientProtocol] | None = None,
        failback_seconds: float | None = None,
        quorum_timeout_seconds: float | None = None,
        quorum_poll_seconds: float = DEFAULT_QUORUM_POLL_SECONDS,
    ) -> None:
        self._settings = settings
        # Pinned failover (KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS). One URL (or none: the Resolver) keeps the
        # single-node behaviour exactly; with two or more, every node failure moves to the next pinned URL.
        self._rpc_urls: tuple[str, ...] = rpc_urls_for(settings)
        self._active_index = 0
        self.rpc_failover_count = 0
        self.rpc_last_failover_at: datetime | None = None
        self._url_client_factory: Callable[[str], RpcClientProtocol] = url_client_factory or self._client_for_url
        self._failback_seconds = settings.kaspa_rpc_failback_seconds if failback_seconds is None else failback_seconds
        self._primary_probe_at = 0.0
        self._quorum_nodes = settings.kaspa_rpc_quorum_nodes if settings.rpc_quorum_active else 1
        self._quorum_timeout = (
            settings.kaspa_rpc_quorum_timeout_seconds if quorum_timeout_seconds is None else quorum_timeout_seconds
        )
        self._quorum_poll = quorum_poll_seconds
        self._witnesses: dict[int, RpcClientProtocol] = {}
        # id(client) -> pinned node index, recorded when the client is created for that index (survives failovers, so a
        # call that was in flight on a node that is no longer active is still attributed to that node).
        self._client_nodes: dict[int, int] = {}
        self._network_id = NetworkId(network_id_for(settings.kaspa_network))
        self._network_type = NETWORK_TYPE_BY_CONFIG[settings.kaspa_network]
        self._expected_node_network = network_id_for(settings.kaspa_network)
        # Node handshake state (``get_server_info``), refreshed on every connect and by the supervisor's health poll.
        # None = unknown (never connected, or a client without ``get_server_info``); surfaced by ``/healthz``.
        self.node_network_ok: bool | None = None
        self.node_network_id: str | None = None
        self.node_synced: bool | None = None
        self.node_utxo_index: bool | None = None
        self.node_virtual_daa_score: int | None = None
        self._client_factory: RpcClientFactory = client_factory or self._default_client_factory
        self._connect_timeout = (
            settings.kaspa_connect_timeout_seconds if connect_timeout_seconds is None else connect_timeout_seconds
        )
        # Whole connect round (all attempts over the pinned nodes) never runs longer than this.
        self._connect_overall_timeout = max(self._connect_timeout, settings.kaspa_connect_overall_timeout_seconds)
        self._pending_closes: dict[asyncio.Task[None], RpcClientProtocol] = {}
        # Same node reconnect after a lost health poll (see refresh_node_status).
        self._same_node_retry_at: float | None = None
        self.rpc_same_node_reconnect_count = 0
        self._rpc_timeout = settings.kaspa_rpc_timeout_seconds if rpc_timeout_seconds is None else rpc_timeout_seconds
        self._backoff_initial = backoff_initial_seconds
        self._backoff_max = backoff_max_seconds
        self._acceptance_poll = acceptance_poll_seconds
        self._client: RpcClientProtocol | None = None
        self._connect_lock = asyncio.Lock()
        self._supervisor: asyncio.Task[None] | None = None
        self._stopping = False

    # ------------------------------------------------------------------ lifecycle

    def _client_for_url(self, url: str) -> RpcClientProtocol:
        return RpcClient(url=url, encoding="borsh", network_id=self._network_id)  # type: ignore[return-value]

    def _default_client_factory(self) -> RpcClientProtocol:
        """The ACTIVE pinned wRPC Borsh URL (own kaspad, e.g. ``ws://kaspad:17210``, or a vetted public wss:// node)
        when one is set, else the public Resolver (testnet-10 only; mainnet refuses to start without a pinned URL)."""
        if self._rpc_urls:
            client = self._url_client_factory(self._rpc_urls[self._active_index])
            self._remember_node(client, self._active_index)
            return client
        return RpcClient(resolver=Resolver(), encoding="borsh", network_id=self._network_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------ pinned failover / failback

    @property
    def can_fail_over(self) -> bool:
        """Two or more pinned URLs: node failures move to the next one instead of retrying the same node."""
        return len(self._rpc_urls) >= 2

    @property
    def quorum_active(self) -> bool:
        """Payments are confirmed on an independent second pinned node before they count as paid."""
        return self._quorum_nodes >= 2

    def _remember_node(self, client: object, index: int) -> None:
        if len(self._client_nodes) > 64:
            self._client_nodes.clear()
        self._client_nodes[id(client)] = index

    # ------------------------------------------------------------------ which nodes served a payment

    def begin_served_nodes(self) -> None:
        """Start tracking, for this task, which pinned nodes serve the current payment's node calls."""
        SERVED_NODES.set(set() if self.quorum_active else None)

    def _note_served(self, client: object) -> None:
        served = SERVED_NODES.get()
        if served is None or not self.quorum_active:
            return
        index = self._client_nodes.get(id(client)) if self._rpc_urls else None
        # -1 = a node whose pinned index is unknown: the confirmation then fails closed.
        served.add(index if index is not None else -1)

    def take_served_nodes(self) -> frozenset[int]:
        """The nodes that served this task's current payment (resets the tracking). Empty = nothing was tracked."""
        served = SERVED_NODES.get()
        SERVED_NODES.set(None)
        return frozenset(served) if served else frozenset()

    def rpc_active_url(self) -> str | None:
        """The active pinned node's ROLE label: "primary", "fallback1" ... "fallback4" (None = the public Resolver).

        Never a URL: hostnames may be private / internal and URL paths may carry provider API keys, so /healthz
        publishes only the position in the pinned list."""
        if not self._rpc_urls:
            return None
        return "primary" if self._active_index == 0 else f"fallback{self._active_index}"

    def rpc_status(self) -> dict[str, Any]:
        """Failover telemetry for ``/healthz`` (no credentials or query strings, ever)."""
        last = self.rpc_last_failover_at
        return {
            "rpc_configured_nodes": len(self._rpc_urls),
            "rpc_active_url": self.rpc_active_url(),
            "rpc_using_fallback": self._active_index != 0,
            "rpc_failover_count": self.rpc_failover_count,
            "rpc_last_failover_at": last.isoformat() if last is not None else None,
            "rpc_quorum_nodes": self._quorum_nodes if self.quorum_active else 1,
        }

    def _fail_over(self, reason: str) -> bool:
        """Move to the next pinned URL (wrapping to the primary); False (no-op) with fewer than two pinned URLs."""
        if not self.can_fail_over:
            return False
        old = self._active_index
        self._active_index = (old + 1) % len(self._rpc_urls)
        self.rpc_failover_count += 1
        self.rpc_last_failover_at = datetime.now(UTC)
        if self._active_index != 0:
            self._primary_probe_at = time.monotonic() + self._failback_seconds
        logger.warning(
            "Kaspa RPC failover #%d: %s -> %s (%s)",
            self.rpc_failover_count,
            redact_rpc_url(self._rpc_urls[old]),
            redact_rpc_url(self._rpc_urls[self._active_index]),
            reason,
        )
        return True

    async def _drop_failed(self, client: RpcClientProtocol | None, reason: str) -> None:
        """Drop the client that just failed. With pinned fallbacks, also fail over, but only when that client is still
        the active one (a concurrent caller may already have moved on), so one outage moves exactly one step."""
        if not self.can_fail_over:
            await self._drop_client()
            return
        async with self._connect_lock:
            if client is not None and self._client is not client:
                return
            dropped, self._client = self._client, None
            self._fail_over(reason)
        if dropped is not None:
            await self._disconnect_quietly(dropped)

    def _info_healthy(self, info: dict[str, Any]) -> bool:
        return (
            normalize_node_network_id(info.get("networkId")) == self._expected_node_network
            and info.get("isSynced") is True
            and info.get("hasUtxoIndex") is True
        )

    async def _connect_checked(self, url: str, index: int) -> tuple[RpcClientProtocol, dict[str, Any]]:
        """A fresh client on ``url`` (pinned index ``index``) whose get_server_info is healthy, else raises."""
        client = self._url_client_factory(url)
        self._remember_node(client, index)
        try:
            await asyncio.wait_for(
                client.connect(
                    block_async_connect=True,
                    strategy="fallback",
                    timeout_duration=max(1, int(self._connect_timeout * 1000)),
                ),
                self._connect_timeout * 1.25,
            )
            info = await self._require_healthy(client, url)
        except BaseException:
            await self._disconnect_quietly(client)
            raise
        return client, info

    async def _require_healthy(self, client: RpcClientProtocol, url: str) -> dict[str, Any]:
        get_server_info = getattr(client, "get_server_info", None)
        if not client.is_connected or get_server_info is None or not callable(get_server_info):
            raise RpcUnavailableError(f"Kaspa node {redact_rpc_url(url)} is not connected")
        info = _as_dict(await asyncio.wait_for(get_server_info(), self._rpc_timeout))
        if not self._info_healthy(info):
            raise RpcUnavailableError(
                f"Kaspa node {redact_rpc_url(url)} is not a synced, UTXO-indexed {self._expected_node_network} node"
            )
        return info

    async def _probe_primary(self) -> None:
        """While on a fallback: at most once per KASPA_RPC_FAILBACK_SECONDS, fail back to the primary if it is healthy.

        The probe uses its own client; the live fallback connection is only replaced after the primary passed the
        full handshake, so a primary that is still flaky never causes a flap."""
        self._primary_probe_at = time.monotonic() + self._failback_seconds
        try:
            candidate, info = await self._connect_checked(self._rpc_urls[0], index=0)
        except Exception as exc:
            logger.info("Kaspa RPC primary still unhealthy, staying on the fallback: %s", exc)
            return
        async with self._connect_lock:
            old, self._client = self._client, candidate
            previous = self._active_index
            self._active_index = 0
            self._apply_server_info(info)
        logger.warning(
            "Kaspa RPC failback: %s -> %s (primary healthy again)",
            redact_rpc_url(self._rpc_urls[previous]),
            redact_rpc_url(self._rpc_urls[0]),
        )
        if old is not None and old is not candidate:
            await self._disconnect_quietly(old)

    async def start(self) -> None:
        """Connect (best effort) and launch the background reconnect supervisor. Async; idempotent."""
        if self._supervisor is not None and not self._supervisor.done():
            return
        self._stopping = False
        try:
            await self._connect_once()
        except RpcUnavailableError as exc:
            logger.warning("initial Kaspa RPC connect failed, supervisor will retry: %s", exc.message)
        self._supervisor = asyncio.create_task(self._supervise(), name="kaspa-engine-supervisor")

    async def stop(self) -> None:
        """Stop the supervisor and close the connection. Async; safe to call repeatedly."""
        self._stopping = True
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None:
            supervisor.cancel()
            await asyncio.gather(supervisor, return_exceptions=True)
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), self._rpc_timeout)
            except Exception as exc:
                logger.warning("Kaspa RPC disconnect failed: %s", exc)
        for index in list(self._witnesses):
            await self._drop_witness(index)
        await self._drain_pending_closes()

    def is_connected(self) -> bool:
        client = self._client
        return client is not None and bool(client.is_connected)

    async def _connect_once(self) -> RpcClientProtocol:
        """Return a connected client, connecting under a lock so concurrent callers share one attempt.

        Each attempt gets the full connect budget (kaspa_connect_timeout_seconds). It is no longer split across the
        attempts, which left about 1.2 s per pinned node with 5 nodes and 6 s. The whole round is capped by
        kaspa_connect_overall_timeout_seconds, including handshakes and disconnects. Every attempt uses a FRESH
        client after a failure: the public
        Resolver sometimes hands out a node that never answers (seen live on testnet-10 for about half of the
        picks), and a new client re-resolves to another node.
        """
        async with self._connect_lock:
            client = self._client
            if client is not None and client.is_connected:
                if not self._handshake_verified():
                    await self._recheck_cached(client)
                return client
            attempts = max(CONNECT_ATTEMPTS, len(self._rpc_urls)) if self.can_fail_over else CONNECT_ATTEMPTS
            deadline = time.monotonic() + self._connect_overall_timeout
            last_error = "Kaspa node connection could not be established"
            refusal: RpcUnavailableError | None = None
            for attempt in range(attempts):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    last_error = "Kaspa node connection budget exhausted"
                    break
                per_attempt = min(self._connect_timeout, remaining)
                if client is None:
                    client = self._client_factory()
                self._client = client
                try:
                    await asyncio.wait_for(
                        client.connect(
                            block_async_connect=True,
                            strategy="fallback",
                            timeout_duration=max(1, int(per_attempt * 1000)),
                        ),
                        min(per_attempt * 1.25, max(0.0, deadline - time.monotonic())),
                    )
                except TimeoutError:
                    last_error = "Kaspa node connection timed out"
                except Exception as exc:
                    last_error = f"Kaspa node connection failed: {exc}"
                else:
                    if client.is_connected:
                        try:
                            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                                await self._check_node(client)
                        except NODE_REFUSALS as exc:
                            # Hard fail: never keep (or retry within this call into) a node on the wrong network or
                            # without a UTXO index. The supervisor keeps retrying with backoff and refuses every time.
                            logger.error("refusing Kaspa node connection: %s", exc.message)
                            self._client = None
                            await self._disconnect_before(client, deadline)
                            if not self.can_fail_over:
                                raise
                            refusal, last_error = exc, exc.message
                        except TimeoutError:
                            last_error = "Kaspa node did not answer get_server_info in time"
                            await self._disconnect_before(client, deadline)
                        except Exception as exc:
                            last_error = f"Kaspa node get_server_info failed: {exc}"
                            await self._disconnect_before(client, deadline)
                        else:
                            if self.can_fail_over and self.node_network_ok is True and self.node_synced is not True:
                                # With pinned fallbacks an unsynced node is skipped instead of kept and gated.
                                last_error = "Kaspa node is not synced (isSynced is not true)"
                                await self._disconnect_before(client, deadline)
                            else:
                                logger.info(
                                    "connected to Kaspa node on %s (%s)",
                                    self._settings.kaspa_network,
                                    self.rpc_active_url() or "resolver",
                                )
                                return client
                    else:
                        last_error = "Kaspa node connection could not be established"
                logger.warning("Kaspa connect attempt %d/%d failed: %s", attempt + 1, attempts, last_error)
                self._client = None
                client = None
                self._fail_over(last_error)
            if refusal is not None and last_error == refusal.message:
                raise refusal
            raise RpcUnavailableError(last_error)

    def _handshake_verified(self) -> bool:
        return self.node_network_ok is True and self.node_synced is True and self.node_utxo_index is True

    async def _recheck_cached(self, client: RpcClientProtocol) -> None:
        """A cached connection whose handshake is not fully verified is re-checked before it is handed out."""
        try:
            await self._check_node(client)
        except NODE_REFUSALS as exc:
            logger.error("dropping Kaspa node connection: %s", exc.message)
            self._client = None
            await self._disconnect_quietly(client)
            raise
        except TimeoutError as exc:
            self.node_synced = None
            raise RpcUnavailableError("Kaspa node did not answer get_server_info in time") from exc
        except Exception as exc:
            self.node_synced = None
            raise RpcUnavailableError(f"Kaspa node get_server_info failed: {exc}") from exc

    def _require_synced(self) -> None:
        """Fail closed while a handshaken node is not (known to be) synced. Clients without `get_server_info`
        (test doubles) never run a handshake, leave `node_network_ok` None and are not gated."""
        if self.node_network_ok is True and self.node_synced is not True:
            raise NodeNotSyncedError("Kaspa node is not synced (isSynced is not true); payments fail closed")

    async def _ready_client(self) -> RpcClientProtocol:
        """A connected client that is safe for payment / UTXO / chain calls (network, UTXO index and sync verified)."""
        client = await self._connect_once()
        if self.can_fail_over and self.node_network_ok is True and self.node_synced is not True:
            await self._drop_failed(client, "Kaspa node is not synced (isSynced is not true)")
            client = await self._connect_once()
        self._require_synced()
        return client

    async def _check_node(self, client: RpcClientProtocol) -> None:
        """Network + UTXO index + sync handshake from `get_server_info`.

        Raises `NodeNetworkMismatchError` (`networkId` != `KASPA_NETWORK`, missing or malformed) and
        `NodeNoUtxoIndexError` (`hasUtxoIndex` is not exactly True); the callers drop the client. An unsynced node
        (`isSynced` not exactly True) is recorded as `node_synced=False` but kept connected; `_require_synced` gates
        its use. A timeout or RPC error propagates, so an unverified connection is never used. A client without
        `get_server_info` (test doubles only; `kaspa.RpcClient` always has it) leaves the state unknown.
        """
        get_server_info = getattr(client, "get_server_info", None)
        if get_server_info is None or not callable(get_server_info):
            self.node_network_ok = None
            self.node_network_id = None
            self.node_synced = None
            self.node_utxo_index = None
            self.node_virtual_daa_score = None
            return
        info = _as_dict(await asyncio.wait_for(get_server_info(), self._rpc_timeout))
        self._apply_server_info(info)

    def _apply_server_info(self, info: dict[str, Any]) -> None:
        reported = normalize_node_network_id(info.get("networkId"))
        self.node_network_id = reported
        if reported != self._expected_node_network:
            self.node_network_ok = False
            self.node_synced = None
            self.node_utxo_index = None
            self.node_virtual_daa_score = None
            raise NodeNetworkMismatchError(
                f"Kaspa node reports network {reported or 'unknown'!r} but KASPA_NETWORK is "
                f"{self._settings.kaspa_network} ({self._expected_node_network})"
            )
        self.node_network_ok = True
        # Strict booleans only: anything but exactly True (False, None, "true", 1, missing) is NOT synced / indexed.
        self.node_synced = info.get("isSynced") is True
        score = info.get("virtualDaaScore")
        valid_score = type(score) is int and 0 <= score <= MAX_DAA_SCORE
        self.node_virtual_daa_score = score if valid_score else None
        self.node_utxo_index = info.get("hasUtxoIndex") is True
        if not self.node_utxo_index:
            raise NodeNoUtxoIndexError("Kaspa node does not report hasUtxoIndex=true (start kaspad with --utxoindex)")

    async def refresh_node_status(self) -> None:
        """Re-run the handshake on the live connection (supervisor health poll).

        A network mismatch or a missing UTXO index drops the client (the supervisor then keeps refusing to use that
        node); an unsynced node stays connected but gated. Any other failure keeps the connection and marks the sync
        state unknown, which `/healthz` reports as degraded and `_require_synced` treats as not synced.
        """
        client = self._client
        if client is None or not client.is_connected:
            return
        try:
            await self._check_node(client)
        except NODE_REFUSALS as exc:
            logger.error("dropping Kaspa node connection: %s", exc.message)
            await self._drop_failed(client, exc.message)
        except Exception as exc:
            detail = describe_rpc_error(exc)
            logger.warning("Kaspa node status poll failed (worker %d): %s", os.getpid(), detail)
            self.node_synced = None
            # A dropped or timed out socket is often a transient public node hiccup: try the SAME node once
            # before moving to the next pinned node (or, with one node, before waiting for the supervisor).
            if await self._same_node_reconnect(client):
                return
            if self.can_fail_over and self._client is None:
                async with self._connect_lock:
                    if self._client is None:
                        self._fail_over(f"health poll failed: {detail}")
                return
            if self.can_fail_over:
                await self._drop_failed(client, f"health poll failed: {detail}")
        else:
            if self.can_fail_over and self.node_network_ok is True and self.node_synced is not True:
                await self._drop_failed(client, "Kaspa node is not synced (isSynced is not true)")

    async def _open_same_node(self) -> RpcClientProtocol | None:
        """A fresh client on the active node that passed the handshake, or None."""
        fresh = self._client_factory()
        if fresh is self._client:
            return None  # a factory that reuses the live client cannot open a separate connection
        try:
            await asyncio.wait_for(
                fresh.connect(
                    block_async_connect=True,
                    strategy="fallback",
                    timeout_duration=max(1, int(self._connect_timeout * 1000)),
                ),
                self._connect_timeout * 1.25,
            )
            if not fresh.is_connected:
                raise RpcUnavailableError("Kaspa node connection could not be established")
            await self._check_node(fresh)
            if self.can_fail_over and self.node_network_ok is True and self.node_synced is not True:
                raise NodeNotSyncedError("Kaspa node is not synced (isSynced is not true)")
        except asyncio.CancelledError:
            await self._disconnect_quietly(fresh)
            raise
        except Exception as exc:
            await self._disconnect_quietly(fresh)
            logger.warning(
                "Kaspa RPC same node reconnect failed (worker %d): %s", os.getpid(), describe_rpc_error(exc)
            )
            return None
        return fresh

    async def _same_node_reconnect(self, client: RpcClientProtocol) -> bool:
        """Drop the client whose health poll failed and reconnect to the SAME node once; True when reconnected.

        At most one such attempt per SAME_NODE_RETRY_WINDOW_SECONDS, so a node that keeps dropping is not retried
        forever. The fresh connection must pass the full handshake (network, UTXO index, and sync when pinned
        fallbacks exist); otherwise False and the caller fails over (or drops) exactly as before. Never touches
        payment submission: a payment call that fails still fails closed or retries as it did before.
        """
        now = time.monotonic()
        if self._same_node_retry_at is not None and now - self._same_node_retry_at < SAME_NODE_RETRY_WINDOW_SECONDS:
            return False
        if not self.can_fail_over:
            # Single node: keep the old connection unless a fresh one to the same node passes the handshake,
            # so a transient poll error never drops a connection that still works.
            self._same_node_retry_at = now
            fresh = await self._open_same_node()
            if fresh is None:
                return False
            async with self._connect_lock:
                if self._client is not client:
                    replaced = False
                    stale = fresh
                else:
                    replaced = True
                    stale = client
                    self._client = fresh
            await self._disconnect_quietly(stale)
            if replaced:
                self.rpc_same_node_reconnect_count += 1
                logger.warning(
                    "Kaspa RPC reconnected to the same node %s after a failed health poll (worker %d, reconnect #%d)",
                    self.rpc_active_url() or "resolver",
                    os.getpid(),
                    self.rpc_same_node_reconnect_count,
                )
            return True
        async with self._connect_lock:
            if self._client is not client:
                return True  # a concurrent caller already replaced the failed client
            self._client = None
            self._same_node_retry_at = now
        await self._disconnect_quietly(client)
        fresh_or_none = await self._open_same_node()
        if fresh_or_none is None:
            return False
        fresh = fresh_or_none
        async with self._connect_lock:
            taken = self._client is not None
            if not taken:
                self._client = fresh
        if taken:
            await self._disconnect_quietly(fresh)
            return True
        self.rpc_same_node_reconnect_count += 1
        logger.warning(
            "Kaspa RPC reconnected to the same node %s after a failed health poll (worker %d, reconnect #%d)",
            self.rpc_active_url() or "resolver",
            os.getpid(),
            self.rpc_same_node_reconnect_count,
        )
        return True

    def node_status(self) -> dict[str, Any]:
        """Last known node handshake state for ``/healthz``: network, sync, UTXO index and virtual DAA score."""
        return {
            "node_network_ok": self.node_network_ok,
            "node_synced": self.node_synced,
            "node_utxo_index": self.node_utxo_index,
            "virtual_daa_score": self.node_virtual_daa_score,
        }

    async def _disconnect_before(self, client: RpcClientProtocol, deadline: float) -> None:
        """Close a refused or unverified client without extending the connect round past its deadline.

        The close runs as a tracked task. If the round's deadline passes first, the same task continues in the
        background, so reaching the deadline never cancels the close and leaves the connection open.
        """
        task = asyncio.create_task(self._close_discarded(client))
        self._pending_closes[task] = client
        task.add_done_callback(self._close_finished)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            await asyncio.wait({task}, timeout=remaining)

    def _close_finished(self, task: asyncio.Task[None]) -> None:
        self._pending_closes.pop(task, None)
        _consume_close_result(task)

    async def _close_discarded(self, client: RpcClientProtocol) -> None:
        try:
            graceful = asyncio.ensure_future(client.disconnect())
        except Exception:
            await self._force_close(client)
            return
        try:
            done, _ = await asyncio.wait({graceful}, timeout=self._rpc_timeout)
            if done and not graceful.cancelled() and graceful.exception() is None:
                return
        finally:
            if not graceful.done():
                graceful.cancel()
            graceful.add_done_callback(_consume_close_result)
        await self._force_close(client)

    async def _force_close(self, client: RpcClientProtocol) -> None:
        """Retry closing when a graceful disconnect failed or did not finish in time."""
        try:
            # Only disconnect() both closes the Kaspa WebSocket and stops the SDK from reconnecting.
            result = client.disconnect()
            if inspect.isawaitable(result):
                retry = asyncio.ensure_future(result)
                done, _ = await asyncio.wait({retry}, timeout=FORCE_CLOSE_TIMEOUT_SECONDS)
                if not done:
                    retry.cancel()
                    logger.warning("Kaspa RPC forced close timed out")
                retry.add_done_callback(_consume_close_result)
                if done and not retry.cancelled():
                    error = retry.exception()
                    if error is not None:
                        logger.warning("Kaspa RPC forced close failed: %s", type(error).__name__)
        except Exception as exc:
            logger.warning("Kaspa RPC forced close failed: %s", type(exc).__name__)

    async def _drain_pending_closes(self) -> None:
        """Finish every tracked close before the engine stops."""
        while self._pending_closes:
            pending = dict(self._pending_closes)
            _, waiting = await asyncio.wait(set(pending), timeout=self._rpc_timeout)
            if waiting:
                for task in waiting:
                    task.cancel()
                await asyncio.wait(waiting, timeout=FORCE_CLOSE_TIMEOUT_SECONDS)
                # Force closing is independent of the cancelled task, including a task cancelled before it started.
                await asyncio.gather(
                    *(self._force_close(pending[task]) for task in waiting),
                    return_exceptions=True,
                )
            for task in pending:
                if task.done():
                    self._pending_closes.pop(task, None)
                elif task in self._pending_closes:
                    logger.warning("Kaspa RPC close task did not stop during shutdown")
                    self._pending_closes.pop(task, None)

    async def _disconnect_quietly(self, client: RpcClientProtocol) -> None:
        try:
            await asyncio.wait_for(client.disconnect(), self._rpc_timeout)
        except Exception as exc:
            logger.debug("ignoring disconnect error after a failed node handshake: %s", exc)

    async def _supervise(self) -> None:
        delay = self._backoff_initial
        while not self._stopping:
            if self.is_connected():
                delay = self._backoff_initial
                await self.refresh_node_status()
                if self._active_index != 0 and self.is_connected() and time.monotonic() >= self._primary_probe_at:
                    await self._probe_primary()
                if not self.is_connected():
                    continue  # the poll dropped the client: reconnect now instead of waiting a poll interval
                await asyncio.sleep(HEALTH_POLL_SECONDS)
                continue
            try:
                await self._connect_once()
                delay = self._backoff_initial
            except RpcUnavailableError as exc:
                logger.warning("Kaspa RPC reconnect failed (retry in %.1fs): %s", delay, exc.message)
                await asyncio.sleep(delay + random.uniform(0, delay / 4))
                delay = min(delay * 2, self._backoff_max)

    # ------------------------------------------------------------------ pipeline

    async def verify_and_submit(self, signature: PaymentSignature, required: PaymentRequired) -> VerifiedPayment:
        """Full pipeline: ``verify`` -> ``resolve_inputs`` -> ``settle``."""
        verified, tx = self.verify(signature, required)
        await self.resolve_inputs(signature, tx)
        return await self.settle(tx, verified, required)

    def verify(self, signature: PaymentSignature, required: PaymentRequired) -> tuple[VerifiedPayment, Transaction]:
        """Pure, network-free verification. Returns the verified payment and the parsed, re-finalised transaction.

        Input amounts used here are the ones embedded in ``rawTx``; ``resolve_inputs`` replaces them with node data.
        """
        self._check_network(signature, required)
        tx = self._parse_transaction(signature)
        self._check_payload(tx, signature.nonce, required.nonce)
        self._check_payer_proof(signature)
        input_values, input_scripts = self._read_inputs(tx.to_dict())
        self._check_payer(signature.payerAddress, set(input_scripts))
        merchant_paid, fee_paid = self._check_outputs(tx, required)
        self._check_mass(tx, input_values)
        return (
            VerifiedPayment(
                tx_id=tx.id,
                payer_address=signature.payerAddress,
                total_sompi=merchant_paid + fee_paid,
                merchant_sompi=merchant_paid,
                fee_sompi=fee_paid,
            ),
            tx,
        )

    async def resolve_inputs(self, signature: PaymentSignature, tx: Transaction) -> NodeInputs:
        """Fetch each input's UTXO entry from the node and re-check payer attribution and mass on node values.

        Looks up the confirmed UTXO set (``get_utxos_by_addresses``) and unconfirmed outputs paying the same addresses
        (``get_mempool_entries_by_addresses``, receiving side). The addresses queried are ``payerAddress`` plus the
        owners of the embedded input scripts. Missing or mismatching entries raise ``invalid_payment_header``; an
        unreachable or failing node raises ``RpcUnavailableError``.
        """
        self.begin_served_nodes()
        tx_dict = tx.to_dict()
        embedded_values, embedded_scripts = self._read_inputs(tx_dict)
        outpoints = self._read_outpoints(tx_dict)
        addresses = self._lookup_addresses(signature.payerAddress, embedded_scripts)

        utxo_response = await self._rpc(
            "get_utxos_by_addresses", lambda client: client.get_utxos_by_addresses({"addresses": addresses})
        )
        mempool_response = await self._rpc(
            "get_mempool_entries_by_addresses",
            lambda client: client.get_mempool_entries_by_addresses(
                {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
            ),
        )
        known = self._index_node_utxos(utxo_response, mempool_response)

        values: list[int] = []
        scripts: list[ScriptKey] = []
        for index, outpoint in enumerate(outpoints):
            entry = known.get(outpoint)
            if entry is None:
                raise PaymentVerificationError(
                    "invalid_payment_header",
                    f"input {index} spends {outpoint[0]}:{outpoint[1]}, which the node does not know as unspent",
                )
            node_value, node_script = entry
            if node_value != embedded_values[index] or node_script != embedded_scripts[index]:
                raise PaymentVerificationError(
                    "invalid_payment_header", f"input {index} UTXO entry does not match the node's entry"
                )
            values.append(node_value)
            scripts.append(node_script)

        self._check_payer(signature.payerAddress, set(scripts))
        storage_mass = self._check_mass(tx, values)
        return NodeInputs(values=tuple(values), scripts=tuple(scripts), storage_mass=storage_mass)

    async def settle(self, tx: Transaction, verified: VerifiedPayment, required: PaymentRequired) -> VerifiedPayment:
        """Submit ``tx`` and wait for finality according to ``settings.settlement_mode``.

        The payload nonce is re-checked against ``required.nonce`` first, which is what makes a duplicate
        ("already in mempool/accepted") reply safe to treat as success.
        """
        tx.finalize()
        if tx.id != verified.tx_id:
            raise PaymentVerificationError("invalid_payment_header", "transaction does not match the verified payment")
        self._check_payload(tx, required.nonce, required.nonce)
        accepted_mode = self._settings.settlement_mode == "accepted"
        start_hash = await self._sink_hash() if accepted_mode else ""
        already_accepted = await self._submit(tx, verified.tx_id)
        if accepted_mode and not already_accepted:
            await self._wait_for_acceptance(verified.tx_id, start_hash)
        await self.confirm_outputs_on_quorum(
            verified.tx_id, self._tx_outputs(tx, (0, 1)), allow_mempool=not accepted_mode
        )
        return verified

    # ------------------------------------------------------------------ k402 kaspa-utxo (CONTRACT v2.9)

    async def verify_k402(
        self, tx_id: str, offer: K402UtxoOffer, *, required_payload: bytes | None = None
    ) -> VerifiedPayment:
        """Find the k402 payer's own transaction ``tx_id`` on the node and check its outputs against ``offer``.

        The payer has already submitted the transaction, so nothing is submitted here. Lookup order:

        1. ``accepted`` mode: read the sink hash FIRST (the acceptance poll starts there).
        2. Mempool entries received by the merchant or treasury address: the full transaction, so every output is
           checked by index and script. In ``accepted`` mode the virtual chain is then polled until it accepts
           ``tx_id``; if that times out, the UTXO index is consulted once (it may have been accepted at the sink).
        3. Otherwise the UTXO index (``get_utxos_by_addresses`` for the merchant and treasury addresses), which
           holds only outputs of accepted transactions.

        Raises ``payment_not_found`` (the payer should retry the same header shortly) when the transaction is not
        visible yet, or a split error from ``check_k402_outputs``. A spent merchant or treasury output that is no
        longer in the mempool or UTXO index cannot be checked and is refused, never assumed.

        With required_payload (MPP txid payments) the transaction must also carry exactly that payload, compared
        in constant time. The payload is read from the mempool entry when the transaction is still there; once it
        is accepted and only in the UTXO index (which has no payload), it is read from the Kaspa REST indexer.
        A missing, malformed or different payload is ``invalid_payment_header``; an indexer that cannot answer is
        ``RpcUnavailableError``.
        """
        self.begin_served_nodes()
        self._check_k402_network(offer)
        floor = self._settings.min_output_sompi
        accepted_mode = self._settings.settlement_mode == "accepted"
        addresses = sorted({offer.pay_to.lower(), offer.facilitator_fee.to.lower()})
        start_hash = await self._sink_hash() if accepted_mode else ""
        mempool_response = await self._rpc(
            "get_mempool_entries_by_addresses",
            lambda client: client.get_mempool_entries_by_addresses(
                {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
            ),
        )
        in_mempool = self._k402_mempool_outputs(mempool_response, tx_id)
        if in_mempool is not None:
            verified = check_k402_outputs(tx_id, in_mempool, offer, floor)
            if required_payload is not None:
                self._check_required_payload(tx_id, self._mempool_payload(mempool_response, tx_id), required_payload)
            if accepted_mode:
                try:
                    await self._wait_for_acceptance(tx_id, start_hash)
                except RpcUnavailableError as exc:
                    if not await self._k402_utxo_outputs(addresses, tx_id):
                        raise PaymentVerificationError(
                            "payment_not_found", f"transaction {tx_id} is not accepted yet; retry shortly"
                        ) from exc
            await self.confirm_outputs_on_quorum(
                tx_id, self._k402_paid_outputs(in_mempool, offer), allow_mempool=not accepted_mode
            )
            return verified
        accepted_outputs = await self._k402_utxo_outputs(addresses, tx_id)
        if not accepted_outputs:
            raise PaymentVerificationError(
                "payment_not_found",
                f"transaction {tx_id} pays neither the merchant nor the treasury on this node yet; retry shortly",
            )
        verified = check_k402_outputs(tx_id, accepted_outputs, offer, floor)
        if required_payload is not None:
            self._check_required_payload(tx_id, await self._indexed_tx_payload(tx_id), required_payload)
        await self.confirm_outputs_on_quorum(
            tx_id, self._k402_paid_outputs(accepted_outputs, offer), allow_mempool=False
        )
        return verified

    @staticmethod
    def _check_required_payload(tx_id: str, payload_hex: str | None, required_payload: bytes) -> None:
        """Require the transaction payload to be exactly required_payload (constant-time comparison)."""
        mismatch = PaymentVerificationError(
            "invalid_payment_header",
            f"transaction {tx_id} must carry the payload {required_payload.decode('ascii', 'replace')!r} "
            "of this MPP challenge",
        )
        if not payload_hex:
            raise mismatch
        try:
            payload = bytes.fromhex(payload_hex)
        except ValueError:
            raise mismatch from None
        if not hmac.compare_digest(payload, required_payload):
            raise mismatch

    async def _indexed_tx_payload(self, tx_id: str) -> str | None:
        """The payload hex of an accepted transaction, from the Kaspa REST indexer (None when it has none).

        The node's UTXO index does not expose payloads, so an accepted transaction that already left the mempool
        is read from the indexer. Raises RpcUnavailableError when the indexer cannot answer or does not know the
        transaction yet, so the payer can retry.
        """
        base = self._settings.kaspa_rest_url or KASPA_REST_URL_BY_NETWORK[self._settings.kaspa_network]
        url = f"{base.rstrip('/')}/transactions/{tx_id}"
        try:
            async with httpx.AsyncClient(timeout=self._rpc_timeout) as client:
                response = await client.get(url, params={"inputs": "false", "outputs": "false"})
        except httpx.HTTPError as exc:
            raise RpcUnavailableError("the Kaspa indexer could not be reached; retry shortly") from exc
        if response.status_code != 200:
            raise RpcUnavailableError(
                f"the Kaspa indexer answered {response.status_code} for transaction {tx_id}; retry shortly"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise RpcUnavailableError("the Kaspa indexer returned an unreadable transaction") from exc
        record = _as_dict(body)
        reported = record.get("transaction_id")
        if not isinstance(reported, str) or reported.lower() != tx_id:
            raise RpcUnavailableError("the Kaspa indexer returned another transaction; retry shortly")
        payload = record.get("payload")
        if payload is None:
            return None
        if not isinstance(payload, str):
            raise PaymentVerificationError(
                "invalid_payment_header", f"the payload of {tx_id} is malformed in the indexer reply"
            )
        return payload.lower()

    @staticmethod
    def _k402_paid_outputs(outputs: OutputMap, offer: K402UtxoOffer) -> OutputMap:
        """The outputs of a verified k402 payment that pay the merchant or the facilitator (never payer change)."""
        wanted = {
            _script_key(offer.pay_to, what="pay_to", code="invalid_payment_header"),
            _script_key(offer.facilitator_fee.to, what="facilitator_fee.to", code="invalid_payment_header"),
        }
        return {index: entry for index, entry in outputs.items() if entry[1] in wanted}

    def _check_k402_network(self, offer: K402UtxoOffer) -> None:
        settings = self._settings
        expected = k402_network_label(settings.kaspa_network)
        if offer.network != expected:
            raise PaymentVerificationError(
                "wrong_network", f"k402 offer network {offer.network} does not match gateway network {expected}"
            )
        prefix = NETWORK_ADDRESS_PREFIX[settings.kaspa_network]
        for label, address in (("pay_to", offer.pay_to), ("facilitator_fee.to", offer.facilitator_fee.to)):
            if not _has_prefix(address, prefix):
                raise PaymentVerificationError(
                    "wrong_network", f"{label} must use the '{prefix}:' prefix on {settings.kaspa_network}"
                )

    @staticmethod
    def _k402_mempool_outputs(response: object, tx_id: str) -> OutputMap | None:
        """Every output of ``tx_id`` from a ``get_mempool_entries_by_addresses`` reply, or None when it is absent."""
        for by_address in _as_list(_as_dict(response).get("entries")):
            for mempool_entry in _as_list(_as_dict(by_address).get("receiving")):
                transaction = _as_dict(_as_dict(mempool_entry).get("transaction"))
                entry_id = _as_dict(transaction.get("verboseData")).get("transactionId")
                if not isinstance(entry_id, str) or entry_id.lower() != tx_id:
                    continue
                outputs: OutputMap = {}
                for index, output in enumerate(_as_list(transaction.get("outputs"))):
                    output_dict = _as_dict(output)
                    value = output_dict.get("value")
                    script = parse_script_key(output_dict.get("scriptPublicKey"))
                    if isinstance(value, bool) or not isinstance(value, int) or script is None:
                        raise PaymentVerificationError(
                            "invalid_payment_header", f"output {index} of {tx_id} is malformed in the node's reply"
                        )
                    outputs[index] = (value, script)
                return outputs
        return None

    async def _k402_utxo_outputs(self, addresses: list[str], tx_id: str) -> OutputMap:
        """Unspent outputs of ``tx_id`` that pay one of ``addresses``, from the node's UTXO index (accepted only)."""
        response = await self._rpc(
            "get_utxos_by_addresses", lambda client: client.get_utxos_by_addresses({"addresses": addresses})
        )
        return self._utxo_outputs(response, tx_id)

    @staticmethod
    def _utxo_outputs(response: object, tx_id: str) -> OutputMap:
        """Unspent outputs of ``tx_id`` in a ``get_utxos_by_addresses`` reply, by output index."""
        outputs: OutputMap = {}
        for entry in _as_list(_as_dict(response).get("entries")):
            entry_dict = _as_dict(entry)
            outpoint = _as_dict(entry_dict.get("outpoint"))
            utxo = _as_dict(entry_dict.get("utxoEntry"))
            entry_tx, index, amount = outpoint.get("transactionId"), outpoint.get("index"), utxo.get("amount")
            if not isinstance(entry_tx, str) or entry_tx.lower() != tx_id:
                continue
            script = parse_script_key(utxo.get("scriptPublicKey"))
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or isinstance(amount, bool)
                or not isinstance(amount, int)
                or script is None
            ):
                raise PaymentVerificationError(
                    "invalid_payment_header", f"a UTXO of {tx_id} is malformed in the node's reply"
                )
            outputs[index] = (amount, script)
        return outputs

    # ------------------------------------------------------------------ independent second-node confirmation

    @staticmethod
    def _tx_outputs(tx: Transaction, indices: Iterable[int]) -> OutputMap:
        """``{index: (value, script)}`` of the given outputs of a locally verified transaction."""
        outputs: OutputMap = {}
        tx_outputs = tx.outputs
        for index in indices:
            if 0 <= index < len(tx_outputs):
                script = parse_script_key(tx_outputs[index].script_public_key)
                if script is not None:
                    outputs[index] = (int(tx_outputs[index].value), script)
        return outputs

    def _address_for_script(self, script: ScriptKey) -> str:
        version, script_hex = script
        # The stub types the script as the opaque Binary class; the binding accepts bytes.
        spk = ScriptPublicKey(version, bytes.fromhex(script_hex))  # type: ignore[arg-type]
        return str(address_from_script_public_key(spk, self._network_type).to_string()).lower()

    def _witness_order(self, exclude: frozenset[int]) -> list[int]:
        """Pinned nodes other than those in @@exclude@@ (the nodes that served the payment), primary first."""
        return [index for index in range(len(self._rpc_urls)) if index not in exclude]

    async def _witness_client(self, index: int) -> RpcClientProtocol:
        client = self._witnesses.get(index)
        url = self._rpc_urls[index]
        if client is not None and client.is_connected:
            await self._require_healthy(client, url)
            return client
        self._witnesses.pop(index, None)
        client, _info = await self._connect_checked(url, index)
        self._witnesses[index] = client
        return client

    async def _drop_witness(self, index: int) -> None:
        client = self._witnesses.pop(index, None)
        if client is not None:
            await self._disconnect_quietly(client)

    async def _witness_sees(self, index: int, tx_id: str, expected: OutputMap, *, allow_mempool: bool) -> bool:
        """True when node ``index`` reports every expected output identically; False while any is missing.
        A different value or script for an expected output is ``QuorumDisagreementError``."""
        client = await self._witness_client(index)
        addresses = sorted({self._address_for_script(script) for _value, script in expected.values()})
        utxo_response = await asyncio.wait_for(
            client.get_utxos_by_addresses({"addresses": addresses}), self._rpc_timeout
        )
        seen: OutputMap = dict(self._utxo_outputs(utxo_response, tx_id))
        if allow_mempool:
            mempool_response = await asyncio.wait_for(
                client.get_mempool_entries_by_addresses(
                    {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
                ),
                self._rpc_timeout,
            )
            for output_index, entry in (self._k402_mempool_outputs(mempool_response, tx_id) or {}).items():
                seen.setdefault(output_index, entry)
        for output_index, entry in expected.items():
            other = seen.get(output_index)
            if other is not None and other != entry:
                role = "primary" if index == 0 else f"fallback{index}"
                # Server log only: the node URL (host / path may be internal). The client-facing message uses the
                # safe role label, never the URL.
                logger.warning(
                    "Kaspa node %s (%s) disagrees on output %d of %s",
                    role,
                    redact_rpc_url(self._rpc_urls[index]),
                    output_index,
                    tx_id,
                )
                raise QuorumDisagreementError(
                    f"an independent Kaspa node ({role}) disagrees on output {output_index} of "
                    f"{tx_id}; the payment is not marked paid"
                )
        return all(output_index in seen for output_index in expected)

    async def confirm_outputs_on_quorum(
        self,
        tx_id: str,
        expected: OutputMap,
        *,
        allow_mempool: bool,
        exclude_indices: frozenset[int] | None = None,
    ) -> None:
        """Before a Kaspa L1 payment counts as paid, independent pinned node(s) must report the same paying outputs
        (UTXO index; also the mempool when ``allow_mempool``, i.e. mempool settlement).

        ``exclude_indices`` are the pinned node indexes that served this payment's verification / lookup / submit /
        acceptance poll. When None, they are the nodes recorded for this task since the payment's verification began
        (``begin_served_nodes``). Those nodes are never asked: a node can never confirm its own answer, even if the
        active node changed (failover or failback) between verification and confirmation.

        No-op unless quorum is active. Needs KASPA_RPC_QUORUM_NODES - 1 confirmations; polls up to
        KASPA_RPC_QUORUM_TIMEOUT_SECONDS for propagation. Fails closed (``RpcUnavailableError``, retryable 503) when the
        verifying nodes are unknown, when ``expected`` is empty, or when too few independent nodes remain. Raises
        ``QuorumDisagreementError`` (``quorum_disagreement``, non-retryable 409) at once on a conflicting answer, and
        ``QuorumUnconfirmedError`` (``rpc_unavailable``, retryable 503) when no independent node could confirm.
        """
        if not self.quorum_active:
            return
        served = self.take_served_nodes()
        exclude = served if exclude_indices is None else frozenset(exclude_indices)
        if not exclude or -1 in exclude or any(not 0 <= index < len(self._rpc_urls) for index in exclude):
            logger.warning("payment %s: the node that verified it is unknown; not marked paid", tx_id)
            raise RpcUnavailableError(
                f"payment {tx_id}: the Kaspa node that verified it could not be identified; retry shortly"
            )
        if not expected:
            logger.warning("payment %s: no paying outputs to confirm on a second node; not marked paid", tx_id)
            raise RpcUnavailableError(f"payment {tx_id}: no paying outputs to confirm on a second node")
        needed = self._quorum_nodes - 1
        witnesses = self._witness_order(exclude)
        if len(witnesses) < needed:
            logger.warning("payment %s: fewer than %d independent Kaspa nodes remain; not marked paid", tx_id, needed)
            raise QuorumUnconfirmedError(
                f"payment {tx_id} cannot be confirmed by {needed} independent Kaspa node(s); retry shortly"
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._quorum_timeout
        confirmed: set[int] = set()
        last = "no independent node answered"
        while True:
            for index in witnesses:
                if index in confirmed:
                    continue
                url = redact_rpc_url(self._rpc_urls[index])
                try:
                    if await self._witness_sees(index, tx_id, expected, allow_mempool=allow_mempool):
                        confirmed.add(index)
                    else:
                        last = f"{url} does not report the payment yet"
                except QuorumDisagreementError as exc:
                    logger.error("quorum disagreement for %s: %s", tx_id, exc.message)
                    raise
                except Exception as exc:
                    last = f"{url} could not be checked: {exc}"
                    await self._drop_witness(index)
                if len(confirmed) >= needed:
                    logger.info("payment %s confirmed by %d independent Kaspa node(s)", tx_id, len(confirmed))
                    return
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._quorum_poll, remaining))
        logger.warning("payment %s not confirmed by an independent Kaspa node: %s", tx_id, last)
        raise QuorumUnconfirmedError(
            f"payment {tx_id} is not yet confirmed by an independent second Kaspa node; retry shortly"
        )

    # ------------------------------------------------------------------ prepaid refund payouts (CONTRACT v2.13)

    def _check_payout_address(self, to_address: str) -> None:
        prefix = NETWORK_ADDRESS_PREFIX[self._settings.kaspa_network]
        if not _has_prefix(to_address, prefix):
            raise PaymentVerificationError(
                "wrong_network", f"the payout address must use the '{prefix}:' prefix on {self._settings.kaspa_network}"
            )

    @staticmethod
    def _mempool_payload(response: object, tx_id: str) -> str | None:
        """The lower-case payload hex of ``tx_id`` in a mempool reply ("" when it carries none), None if absent."""
        for by_address in _as_list(_as_dict(response).get("entries")):
            for mempool_entry in _as_list(_as_dict(by_address).get("receiving")):
                transaction = _as_dict(_as_dict(mempool_entry).get("transaction"))
                entry_id = _as_dict(transaction.get("verboseData")).get("transactionId")
                if not isinstance(entry_id, str) or entry_id.lower() != tx_id:
                    continue
                payload = transaction.get("payload")
                if payload is None:
                    return ""
                if not isinstance(payload, str):
                    raise PaymentVerificationError(
                        "invalid_payment_header", f"the payload of {tx_id} is malformed in the node's reply"
                    )
                return payload.lower()
        return None

    async def verify_payout(
        self, tx_id: str, to_address: str, amount_sompi: int, refund_id: uuid.UUID, *, payload_checked: bool = False
    ) -> None:
        """Check that ``tx_id`` is THIS refund's payout: an output paying ``to_address`` exactly ``amount_sompi``,
        the payload ``kasgate:v1:refund:<refund_id hex>``, and accepted by the virtual chain.

        Nothing is submitted. The sink hash is read first; then the mempool entries received by ``to_address`` give
        the whole transaction (outputs AND payload), and the virtual chain is polled until it accepts ``tx_id``
        (UTXO index once as a fallback). Acceptance is required in every ``settlement_mode``: a refund is marked paid
        only once its payout is accepted. When the transaction is only in the UTXO index (accepted, left the mempool)
        its payload cannot be read there, so it counts only if ``payload_checked`` (the payload was seen earlier).

        Raises ``invalid_payout`` (wrong amount, wrong or missing payload: never this refund's payout),
        ``payout_unconfirmed`` (right outputs and payload, not accepted yet), ``payload_unverified`` (accepted, payload
        never seen: post the signed transaction JSON), ``payment_not_found`` (not visible), ``wrong_network``, a
        malformed-reply ``invalid_payment_header``, or ``RpcUnavailableError``.
        """
        self._check_payout_address(to_address)
        expected_payload = refund_payout_payload(refund_id)
        addresses = [to_address.lower()]
        start_hash = await self._sink_hash()
        mempool_response = await self._rpc(
            "get_mempool_entries_by_addresses",
            lambda client: client.get_mempool_entries_by_addresses(
                {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
            ),
        )
        in_mempool = self._k402_mempool_outputs(mempool_response, tx_id)
        if in_mempool is not None:
            check_payout_outputs(tx_id, in_mempool, to_address, amount_sompi)
            if self._mempool_payload(mempool_response, tx_id) != expected_payload.hex():
                raise PaymentVerificationError(
                    "invalid_payout",
                    f"payout {tx_id} does not carry the payload {expected_payload.decode('ascii')!r} of this refund",
                )
            try:
                await self._wait_for_acceptance(tx_id, start_hash)
            except RpcUnavailableError as exc:
                if not await self._k402_utxo_outputs(addresses, tx_id):
                    raise PaymentVerificationError(
                        "payout_unconfirmed", f"payout {tx_id} is valid but not accepted yet; check again shortly"
                    ) from exc
            return
        accepted_outputs = await self._k402_utxo_outputs(addresses, tx_id)
        if not accepted_outputs:
            raise PaymentVerificationError(
                "payment_not_found", f"payout {tx_id} does not pay the buyer on this node yet; check again shortly"
            )
        check_payout_outputs(tx_id, accepted_outputs, to_address, amount_sompi)
        if not payload_checked:
            raise PaymentVerificationError(
                "payload_unverified",
                f"payout {tx_id} is accepted but its payload was never seen by the gateway; post the signed "
                "transaction JSON (KasWare sendKaspa returns it) as `transaction` to prove it is this refund's payout",
            )

    async def virtual_daa_score(self) -> int:
        """The node's current virtual DAA score (`get_block_dag_info().virtualDaaScore`). Stored at first claim so
        the pre-cancel UTXO scan can ignore outputs accepted before that moment."""
        response = await self._rpc("get_block_dag_info", lambda client: client.get_block_dag_info())
        score = _as_dict(response).get("virtualDaaScore")
        if isinstance(score, bool) or not isinstance(score, int) or score < 0:
            raise PaymentVerificationError(
                "invalid_payment_header", "the node's virtual DAA score is missing or malformed"
            )
        return score

    async def find_refund_payouts(
        self, to_address: str, amount_sompi: int, refund_id: uuid.UUID, *, min_daa_score: int = 0
    ) -> list[PayoutSighting]:
        """Every transaction the node shows that may be this refund's payout, before a buyer cancel of a refund the
        merchant had claimed. Nothing is submitted.

        * Mempool (entries received by ``to_address``): any transaction carrying the payload
          ``kasgate:v1:refund:<refund_id hex>``, whatever it pays (``payload_seen=True``).
        * UTXO index (accepted, payload not readable there): any non-coinbase output paying ``to_address`` exactly
          ``amount_sompi`` whose ``blockDaaScore`` is greater than ``min_daa_score`` (the virtual DAA stored at the
          first claim; outputs accepted at or before the claim are ignored). ``min_daa_score=0`` does not filter.
          The caller skips transactions it already knows.

        Raises ``wrong_network``, a malformed-reply ``invalid_payment_header`` or ``RpcUnavailableError`` (the caller
        must then refuse the cancel: it cannot rule out a payout in flight).
        """
        self._check_payout_address(to_address)
        expected_payload = refund_payout_payload(refund_id).hex()
        addresses = [to_address.lower()]
        mempool_response = await self._rpc(
            "get_mempool_entries_by_addresses",
            lambda client: client.get_mempool_entries_by_addresses(
                {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
            ),
        )
        found: dict[str, PayoutSighting] = {}
        for by_address in _as_list(_as_dict(mempool_response).get("entries")):
            for mempool_entry in _as_list(_as_dict(by_address).get("receiving")):
                transaction = _as_dict(_as_dict(mempool_entry).get("transaction"))
                entry_id = _as_dict(transaction.get("verboseData")).get("transactionId")
                payload = transaction.get("payload")
                if isinstance(entry_id, str) and isinstance(payload, str) and payload.lower() == expected_payload:
                    found[entry_id.lower()] = PayoutSighting(entry_id.lower(), payload_seen=True)
        utxo_response = await self._rpc(
            "get_utxos_by_addresses", lambda client: client.get_utxos_by_addresses({"addresses": addresses})
        )
        for entry in _as_list(_as_dict(utxo_response).get("entries")):
            entry_dict = _as_dict(entry)
            entry_tx = _as_dict(entry_dict.get("outpoint")).get("transactionId")
            utxo = _as_dict(entry_dict.get("utxoEntry"))
            amount = utxo.get("amount")
            if not isinstance(entry_tx, str) or not TX_ID_RE.fullmatch(entry_tx.lower()):
                raise PaymentVerificationError("invalid_payment_header", "a UTXO is malformed in the node's reply")
            if utxo.get("isCoinbase") is True or isinstance(amount, bool) or amount != amount_sompi:
                continue
            if min_daa_score > 0:
                daa = _utxo_daa_score(utxo)
                if daa is not None and daa <= min_daa_score:
                    continue
            found.setdefault(entry_tx.lower(), PayoutSighting(entry_tx.lower(), payload_seen=False))
        return list(found.values())

    def _parse_payout(
        self, transaction: str, payload: bytes, to_address: str, amount_sompi: int
    ) -> tuple[Transaction, str]:
        """Parse and check a merchant-signed payout locally (no network): payload, exact output, native subnetwork."""
        self._check_payout_address(to_address)
        try:
            raw = json.loads(transaction)
        except (ValueError, RecursionError) as exc:
            raise PaymentVerificationError("invalid_payout", "transaction is not valid JSON") from exc
        if not isinstance(raw, dict):
            raise PaymentVerificationError("invalid_payout", "transaction must be a JSON object")
        try:
            tx = Transaction.from_dict(raw)
            tx.finalize()
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise PaymentVerificationError("invalid_payout", f"not a valid Kaspa transaction: {exc}") from exc
        if not tx.inputs:
            raise PaymentVerificationError("invalid_payout", "transaction has no inputs")
        if tx.subnetwork != NATIVE_SUBNETWORK_ID or tx.gas != 0:
            raise PaymentVerificationError("invalid_payout", "only native-subnetwork transactions are accepted")
        if str(tx.payload or "").lower() != payload.hex():
            raise PaymentVerificationError(
                "invalid_payout", f"transaction payload must be {payload.decode('ascii')!r} (hex {payload.hex()})"
            )
        outputs: OutputMap = {}
        for index, output in enumerate(tx.outputs):
            script = parse_script_key(output.script_public_key)
            if script is None:
                raise PaymentVerificationError("invalid_payout", f"output {index} has an unreadable script")
            outputs[index] = (int(output.value), script)
        tx_id = str(tx.id)
        check_payout_outputs(tx_id, outputs, to_address, amount_sompi)
        return tx, tx_id

    def payout_tx_id(self, transaction: str, payload: bytes, to_address: str, amount_sompi: int) -> str:
        """The id of a merchant-signed payout after the same local checks as ``submit_payout``; nothing is sent.

        The gateway records this id (refund -> ``payout_submitted``) BEFORE broadcasting, so a buyer cancel can never
        slip in between the broadcast and the record.
        """
        return self._parse_payout(transaction, payload, to_address, amount_sompi)[1]

    async def submit_payout(
        self, transaction: str, payload: bytes, to_address: str, amount_sompi: int
    ) -> tuple[str, bool]:
        """Broadcast a merchant-signed refund payout and wait for virtual-chain acceptance.

        Returns ``(tx_id, accepted)``: ``accepted`` is False when the node took the transaction but did not accept it
        within ``settlement_timeout_seconds`` (the caller keeps it submitted and re-checks later). Acceptance is
        required in every ``settlement_mode``.

        The transaction must carry ``payload`` (``kasgate:v1:refund:<refund id hex>``) and pay ``to_address`` exactly
        ``amount_sompi``; the node checks the merchant's inputs and signatures. Raises ``invalid_payout``,
        ``tx_rejected`` (node refused it) or ``RpcUnavailableError``.
        """
        tx, tx_id = self._parse_payout(transaction, payload, to_address, amount_sompi)
        start_hash = await self._sink_hash()
        already_accepted = await self._submit(tx, tx_id)
        if not already_accepted:
            try:
                await self._wait_for_acceptance(tx_id, start_hash)
            except RpcUnavailableError as exc:
                logger.warning("refund payout %s submitted but not accepted yet: %s", tx_id, exc.message)
                return tx_id, False
        return tx_id, True

    # ------------------------------------------------------------------ kaspa-exact-v2 (CONTRACT v2.10)

    def verify_exact_v2(
        self,
        payment: ExactV2PaymentPayload,
        requirement: ExactV2Requirements,
        *,
        request_hash: str,
        now: datetime | None = None,
        check_expiry: bool = True,
    ) -> ExactV2Verification:
        """Pure, network-free kaspa-exact-v2 standard-native verification (see ``app.exact_v2``)."""
        if requirement.network != self._settings.kaspa_network:
            raise PaymentVerificationError(
                "wrong_network",
                f"payment network {requirement.network} does not match gateway network {self._settings.kaspa_network}",
            )
        return verify_exact_v2(
            payment,
            requirement,
            request_hash=request_hash,
            network_id=self._network_id,
            network_type=self._network_type,
            now=now or datetime.now(UTC),
            check_expiry=check_expiry,
        )

    async def resolve_exact_v2_inputs(self, verification: ExactV2Verification) -> None:
        """Every embedded UTXO entry must exist on the node (confirmed UTXO set or mempool outputs) with the same
        amount and script; queried by the owners of the input scripts (at most 16)."""
        self.begin_served_nodes()
        addresses = list(verification.lookup_addresses)
        if len(addresses) > MAX_LOOKUP_ADDRESSES:
            raise PaymentVerificationError(
                "invalid_exact_payment", f"payment draws from more than {MAX_LOOKUP_ADDRESSES} payer addresses' UTXOs"
            )
        utxo_response = await self._rpc(
            "get_utxos_by_addresses", lambda client: client.get_utxos_by_addresses({"addresses": addresses})
        )
        mempool_response = await self._rpc(
            "get_mempool_entries_by_addresses",
            lambda client: client.get_mempool_entries_by_addresses(
                {"addresses": addresses, "includeOrphanPool": False, "filterTransactionPool": False}
            ),
        )
        known = self._index_node_utxos(utxo_response, mempool_response)
        for index, outpoint in enumerate(verification.outpoints):
            entry = known.get(outpoint)
            if entry is None:
                raise PaymentVerificationError(
                    "invalid_exact_payment",
                    f"input {index} spends {outpoint[0]}:{outpoint[1]}, which the node does not know as unspent",
                )
            embedded = parse_script_key(verification.input_scripts[index])
            if entry != (verification.input_values[index], embedded):
                raise PaymentVerificationError(
                    "invalid_exact_payment", f"input {index} UTXO entry does not match the node's entry"
                )

    async def settle_exact_v2(self, verification: ExactV2Verification) -> VerifiedPayment:
        """Submit and wait until a chain block ACCEPTS the transaction, whatever ``settlement_mode`` says: the binding
        advertises ``finality: accepted`` and the official client rejects weaker settlement evidence.

        A node "already known" reply is success: the id commits to every output, so the known transaction pays the
        merchant exactly as verified, and the authorization signature already bound it to this request.
        """
        tx = verification.transaction
        tx_id = verification.payment.tx_id
        tx.finalize()
        if tx.id != tx_id:
            raise PaymentVerificationError("invalid_exact_payment", "transaction does not match the verified payment")
        start_hash = await self._sink_hash()
        already_accepted = await self._submit(tx, tx_id)
        if not already_accepted:
            await self._wait_for_acceptance(tx_id, start_hash)
        await self.confirm_outputs_on_quorum(
            tx_id, self._tx_outputs(tx, (verification.payment_output_index,)), allow_mempool=False
        )
        return verification.payment

    # ------------------------------------------------------------------ pure checks

    def _check_network(self, signature: PaymentSignature, required: PaymentRequired) -> None:
        settings = self._settings
        if required.network != settings.kaspa_network:
            raise PaymentVerificationError(
                "wrong_network",
                f"payment network {required.network} does not match gateway network {settings.kaspa_network}",
            )
        prefix = NETWORK_ADDRESS_PREFIX[settings.kaspa_network]
        for label, address in (
            ("payTo", required.payTo),
            ("feeTo", required.platformFee.feeTo),
            ("payerAddress", signature.payerAddress),
        ):
            if not _has_prefix(address, prefix):
                raise PaymentVerificationError(
                    "wrong_network", f"{label} must use the '{prefix}:' prefix on {settings.kaspa_network}"
                )

    @staticmethod
    def _parse_transaction(signature: PaymentSignature) -> Transaction:
        try:
            raw = json.loads(signature.rawTx)
        except (ValueError, RecursionError) as exc:
            raise PaymentVerificationError("invalid_payment_header", "rawTx is not valid JSON") from exc
        if not isinstance(raw, dict):
            raise PaymentVerificationError("invalid_payment_header", "rawTx must be a JSON object")
        try:
            tx = Transaction.from_dict(raw)
            # from_dict keeps the id field it was given; finalize() recomputes it from the content (payload included).
            tx.finalize()
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise PaymentVerificationError(
                "invalid_payment_header", f"rawTx is not a valid Kaspa transaction: {exc}"
            ) from exc
        if tx.id != signature.txId:
            raise PaymentVerificationError("invalid_payment_header", "txId does not match the transaction in rawTx")
        if not tx.inputs:
            raise PaymentVerificationError("invalid_payment_header", "transaction has no inputs")
        if tx.subnetwork != NATIVE_SUBNETWORK_ID or tx.gas != 0:
            raise PaymentVerificationError("invalid_payment_header", "only native-subnetwork transactions are accepted")
        return tx

    @staticmethod
    def _check_payload(tx: Transaction, signature_nonce: str, required_nonce: str) -> None:
        if signature_nonce != required_nonce:
            raise PaymentVerificationError(
                "invalid_payment_header", "PAYMENT-SIGNATURE nonce does not match the PAYMENT-REQUIRED nonce"
            )
        actual = str(tx.payload or "").lower()
        if not actual:
            raise PaymentVerificationError("invalid_payment_header", "transaction payload is missing the payment nonce")
        if actual != payment_payload(required_nonce).hex():
            raise PaymentVerificationError(
                "invalid_payment_header", "transaction payload does not bind this payment's nonce"
            )

    @staticmethod
    def _check_payer_proof(signature: PaymentSignature) -> None:
        """CONTRACT v2.6: ``payerProof`` is a Schnorr signature by the payerAddress key over
        ``payer_proof_message(nonce, txId)``, so someone who only saw the tx in the mempool cannot claim it."""
        version, script = _script_key(signature.payerAddress, what="payerAddress", code="invalid_payment_header")
        match = P2PK_SCHNORR_SCRIPT.fullmatch(script)
        if version != 0 or match is None:
            raise PaymentVerificationError(
                "invalid_payment_header", "payerAddress must be a P2PK Schnorr address (script 20 <x-only key> ac)"
            )
        proof = str(signature.payerProof).lower()
        if not PAYER_PROOF_PATTERN.fullmatch(proof):
            raise PaymentVerificationError("invalid_payment_header", "payerProof must be a 128-hex Schnorr signature")
        message = payer_proof_message(signature.nonce, signature.txId)
        try:
            valid = bool(verify_message(message, proof, PublicKey(match.group(1))))
        except Exception as exc:
            raise PaymentVerificationError("invalid_payment_header", "payerProof is not a valid signature") from exc
        if not valid:
            raise PaymentVerificationError(
                "invalid_payment_header", "payerProof is not a signature by payerAddress over this nonce and txId"
            )

    @staticmethod
    def _read_inputs(tx_dict: dict[str, Any]) -> tuple[list[int], list[ScriptKey]]:
        values: list[int] = []
        scripts: list[ScriptKey] = []
        for index, entry in enumerate(_as_list(tx_dict.get("inputs"))):
            utxo = entry.get("utxo") if isinstance(entry, dict) else None
            if not isinstance(utxo, dict):
                raise PaymentVerificationError("invalid_payment_header", f"input {index} carries no UTXO entry")
            amount = utxo.get("amount")
            script = parse_script_key(utxo.get("scriptPublicKey"))
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0 or script is None:
                raise PaymentVerificationError("invalid_payment_header", f"input {index} has a malformed UTXO entry")
            values.append(amount)
            scripts.append(script)
        return values, scripts

    @staticmethod
    def _read_outpoints(tx_dict: dict[str, Any]) -> list[Outpoint]:
        outpoints: list[Outpoint] = []
        for index, entry in enumerate(_as_list(tx_dict.get("inputs"))):
            previous = _as_dict(_as_dict(entry).get("previousOutpoint"))
            tx_id = previous.get("transactionId")
            out_index = previous.get("index")
            if (
                not isinstance(tx_id, str)
                or not TX_ID_PATTERN.fullmatch(tx_id.lower())
                or isinstance(out_index, bool)
                or not isinstance(out_index, int)
            ):
                raise PaymentVerificationError("invalid_payment_header", f"input {index} has a malformed outpoint")
            outpoints.append((tx_id.lower(), out_index))
        if len(set(outpoints)) != len(outpoints):
            raise PaymentVerificationError("invalid_payment_header", "transaction spends the same outpoint twice")
        return outpoints

    @staticmethod
    def _check_payer(payer_address: str, input_scripts: set[ScriptKey]) -> None:
        payer_script = _script_key(payer_address, what="payerAddress", code="invalid_payment_header")
        if payer_script not in input_scripts:
            raise PaymentVerificationError(
                "invalid_payment_header", "payerAddress does not own any input of the transaction"
            )

    def _check_outputs(self, tx: Transaction, required: PaymentRequired) -> tuple[int, int]:
        outputs = tx.outputs
        if len(outputs) < 2:
            raise PaymentVerificationError(
                "invalid_fee_split", "transaction must contain a merchant output and a platform fee output"
            )
        merchant_script = _script_key(required.payTo, what="payTo", code="invalid_fee_split")
        fee_script = _script_key(required.platformFee.feeTo, what="feeTo", code="invalid_fee_split")
        merchant_out, fee_out = outputs[0], outputs[1]
        expected_merchant = required.merchant_amount_sompi
        expected_fee = required.fee_amount_sompi
        floor = self._settings.min_output_sompi

        if parse_script_key(merchant_out.script_public_key) != merchant_script:
            raise PaymentVerificationError("invalid_fee_split", "output 0 must pay the merchant address")
        if parse_script_key(fee_out.script_public_key) != fee_script:
            raise PaymentVerificationError("invalid_fee_split", "output 1 must pay the KasGate treasury address")
        if fee_out.value != expected_fee:
            raise PaymentVerificationError(
                "invalid_fee_split", f"platform fee output must be exactly {expected_fee} sompi, got {fee_out.value}"
            )
        if merchant_out.value < expected_merchant:
            raise PaymentVerificationError(
                "underpaid",
                f"merchant output is {expected_merchant - merchant_out.value} sompi short of {expected_merchant}",
            )
        if merchant_out.value != expected_merchant:
            raise PaymentVerificationError(
                "invalid_fee_split",
                f"merchant output must be exactly {expected_merchant} sompi, got {merchant_out.value}",
            )
        total = merchant_out.value + fee_out.value
        if total != int(required.amount):
            raise PaymentVerificationError(
                "underpaid", f"payment total {total} does not equal required amount {required.amount}"
            )
        minimum_fee = minimum_fee_sompi(total, floor, required.fee_bps)
        if fee_out.value < minimum_fee:
            raise PaymentVerificationError(
                "invalid_fee_split",
                f"platform fee {fee_out.value} is below max(ceil({required.fee_bps / 100}%), MIN_OUTPUT_SOMPI) of the "
                "payment total "
                f"({minimum_fee})",
            )
        merchant_floor = 2 * floor
        if merchant_out.value < merchant_floor:
            raise PaymentVerificationError(
                "underpaid",
                f"merchant output {merchant_out.value} is below 2*MIN_OUTPUT_SOMPI ({merchant_floor} sompi), "
                "the minimum merchant output",
            )
        return merchant_out.value, fee_out.value

    def _check_mass(self, tx: Transaction, input_values: list[int]) -> int:
        output_values = [int(output.value) for output in tx.outputs]
        if sum(input_values) < sum(output_values):
            raise PaymentVerificationError("tx_rejected", "transaction outputs exceed the declared input value")
        limit = maximum_standard_transaction_mass()
        try:
            storage_mass = calculate_storage_mass(self._network_id, input_values, output_values)
            total_mass = calculate_transaction_mass(self._network_id, tx)
        except Exception as exc:
            raise PaymentVerificationError(
                "invalid_payment_header", f"transaction mass could not be computed: {exc}"
            ) from exc
        if storage_mass is None:
            raise PaymentVerificationError(
                "invalid_payment_header", "storage mass is not computable for this transaction"
            )
        if storage_mass > limit or total_mass > limit:
            raise PaymentVerificationError(
                "tx_rejected", f"transaction mass {max(storage_mass, total_mass)} exceeds the standard maximum {limit}"
            )
        return int(storage_mass)

    # ------------------------------------------------------------------ node input lookup

    def _lookup_addresses(self, payer_address: str, scripts: Iterable[ScriptKey]) -> list[str]:
        addresses = {payer_address.strip().lower()}
        for version, script in scripts:
            try:
                # The stub types the script as the opaque `Binary` class; the binding accepts bytes.
                spk = ScriptPublicKey(version, bytes.fromhex(script))  # type: ignore[arg-type]
                owner = address_from_script_public_key(spk, self._network_type)
            except Exception as exc:
                raise PaymentVerificationError(
                    "invalid_payment_header", "an input is locked by a script with no standard address"
                ) from exc
            addresses.add(owner.to_string().lower())
        if len(addresses) > MAX_LOOKUP_ADDRESSES:
            raise PaymentVerificationError(
                "invalid_payment_header", f"payment draws from more than {MAX_LOOKUP_ADDRESSES} payer addresses' UTXOs"
            )
        return sorted(addresses)

    @staticmethod
    def _index_node_utxos(utxo_response: object, mempool_response: object) -> dict[Outpoint, tuple[int, ScriptKey]]:
        """Map outpoint -> (amount, script) from the confirmed UTXO set plus unconfirmed mempool outputs."""
        known: dict[Outpoint, tuple[int, ScriptKey]] = {}
        for entry in _as_list(_as_dict(utxo_response).get("entries")):
            entry_dict = _as_dict(entry)
            outpoint = _as_dict(entry_dict.get("outpoint"))
            utxo = _as_dict(entry_dict.get("utxoEntry"))
            tx_id, index, amount = outpoint.get("transactionId"), outpoint.get("index"), utxo.get("amount")
            script = parse_script_key(utxo.get("scriptPublicKey"))
            if isinstance(tx_id, str) and isinstance(index, int) and isinstance(amount, int) and script is not None:
                known[(tx_id.lower(), index)] = (amount, script)
        for by_address in _as_list(_as_dict(mempool_response).get("entries")):
            for mempool_entry in _as_list(_as_dict(by_address).get("receiving")):
                transaction = _as_dict(_as_dict(mempool_entry).get("transaction"))
                tx_id = _as_dict(transaction.get("verboseData")).get("transactionId")
                if not isinstance(tx_id, str):
                    continue
                for index, output in enumerate(_as_list(transaction.get("outputs"))):
                    output_dict = _as_dict(output)
                    value = output_dict.get("value")
                    script = parse_script_key(output_dict.get("scriptPublicKey"))
                    if isinstance(value, int) and script is not None:
                        known.setdefault((tx_id.lower(), index), (value, script))
        return known

    # ------------------------------------------------------------------ RPC plumbing

    async def _rpc(self, name: str, call: Callable[[RpcClientProtocol], Awaitable[T]]) -> T:
        """Run a read-only RPC call with one reconnect-and-retry. Any failure is ``RpcUnavailableError``."""
        last_error = "unknown error"
        for attempt in range(2):
            client = await self._ready_client()
            try:
                result = await asyncio.wait_for(call(client), self._rpc_timeout)
                self._note_served(client)
                return result
            except TimeoutError:
                last_error = f"Kaspa node did not answer {name} in time"
            except Exception as exc:
                message = str(exc)
                if not self._is_transport_error(message):
                    raise RpcUnavailableError(f"Kaspa node could not serve {name}: {message}") from exc
                last_error = f"Kaspa node connection error during {name}: {message}"
            await self._drop_failed(client, last_error)
            logger.warning("%s attempt %d failed: %s", name, attempt + 1, last_error)
        raise RpcUnavailableError(last_error)

    async def _sink_hash(self) -> str:
        response = await self._rpc("get_sink", lambda client: client.get_sink())
        sink = _as_dict(response).get("sink")
        if not isinstance(sink, str) or not TX_ID_PATTERN.fullmatch(sink.lower()):
            raise RpcUnavailableError("Kaspa node returned no sink hash")
        return sink.lower()

    async def _wait_for_acceptance(self, tx_id: str, start_hash: str) -> None:
        """Poll the virtual chain from ``start_hash`` until ``tx_id`` is accepted or the settlement timeout passes."""
        loop = asyncio.get_running_loop()
        timeout = self._settings.settlement_timeout_seconds
        deadline = loop.time() + timeout
        request = {"startHash": start_hash, "includeAcceptedTransactionIds": True, "minConfirmationCount": None}
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            client: RpcClientProtocol | None = None
            try:
                client = await asyncio.wait_for(self._ready_client(), remaining)
                response = await asyncio.wait_for(
                    client.get_virtual_chain_from_block(request), min(self._rpc_timeout, remaining)
                )
                self._note_served(client)
            except (TimeoutError, RpcUnavailableError) as exc:
                logger.warning("virtual chain poll for %s failed: %s", tx_id, exc)
                response = None
            except Exception as exc:
                logger.warning("virtual chain poll for %s failed: %s", tx_id, exc)
                if self._is_transport_error(str(exc)):
                    await self._drop_failed(client, f"virtual chain poll failed: {exc}")
                response = None
            if response is not None and self._is_accepted(response, tx_id):
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self._acceptance_poll, remaining))
        raise RpcUnavailableError(f"transaction {tx_id} was not accepted by the virtual chain within {timeout:g}s")

    @staticmethod
    def _is_accepted(response: object, tx_id: str) -> bool:
        for block in _as_list(_as_dict(response).get("acceptedTransactionIds")):
            ids = _as_list(_as_dict(block).get("acceptedTransactionIds"))
            if any(isinstance(item, str) and item.lower() == tx_id for item in ids):
                return True
        return False

    async def _submit(self, tx: Transaction, tx_id: str) -> bool:
        """Submit ``tx``; one reconnect-and-retry on transport failure.

        Returns True when the node reports the transaction as already accepted by consensus, False otherwise.
        A duplicate for the same txId is success; any other node rejection is ``tx_rejected``.
        """
        last_error: str = "unknown error"
        for attempt in range(2):
            client: RpcClientProtocol | None = None
            try:
                client = await self._ready_client()
                await asyncio.wait_for(
                    client.submit_transaction({"transaction": tx, "allowOrphan": False}),
                    self._rpc_timeout,
                )
                self._note_served(client)
                return False
            except PaymentVerificationError:
                raise
            except TimeoutError:
                last_error = "Kaspa node did not answer in time"
            except Exception as exc:
                message = str(exc)
                if self._is_duplicate(message, tx_id):
                    self._note_served(client)
                    logger.info("transaction %s already known to the node with a matching nonce", tx_id)
                    return bool(ALREADY_ACCEPTED_PATTERN.search(message))
                if not self._is_transport_error(message):
                    raise PaymentVerificationError("tx_rejected", f"node rejected the transaction: {message}") from exc
                last_error = f"Kaspa node connection error: {message}"
            await self._drop_failed(client, last_error)
            logger.warning("submit attempt %d for %s failed: %s", attempt + 1, tx_id, last_error)
        raise RpcUnavailableError(last_error)

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        """Node UTXO entries (RPC form) of one address; ``RpcUnavailableError`` if the node is down.

        Starts a fresh served-node record for this task when none is open, so an external verifier (KasGate Pay L1,
        stablecoin swap buyer tx) that looks the payment up here and then asks for the 2-node confirmation excludes
        exactly the node that answered this lookup."""
        if self.quorum_active and SERVED_NODES.get() is None:
            self.begin_served_nodes()
        response = await self._rpc(
            "get_utxos_by_addresses", lambda client: client.get_utxos_by_addresses({"addresses": [address]})
        )
        return [_as_dict(entry) for entry in _as_list(_as_dict(response).get("entries"))]

    async def channel_funding_unspent(self, script_public_key: str, tx_id: str, index: int) -> bool:
        """kasgate-channels-v1 (channel red-team finding 5): is a channel's funding output still unspent?

        One ``get_utxos_by_addresses`` call for the covenant's own P2SH address (``script_public_key`` is the stored
        u16 BE version || script hex), which normally holds exactly that one output, so it costs about what the
        voucher path's ``virtual_daa_score`` call does. False once a close or refund spending it has been accepted.
        ``RpcUnavailableError`` if the node is down; ``ValueError`` if the stored script has no address.
        """
        raw = bytes.fromhex(script_public_key)
        if len(raw) < 3:
            raise ValueError("malformed channel script public key")
        # The stub types the script as the opaque `Binary` class; the binding accepts bytes.
        spk = ScriptPublicKey(int.from_bytes(raw[:2], "big"), raw[2:])  # type: ignore[arg-type]
        try:
            address = address_from_script_public_key(spk, self._network_type).to_string()
        except Exception as exc:
            raise ValueError("channel script public key has no address") from exc
        return find_utxo(await self.utxos_for_address(address), tx_id, index) is not None

    async def broadcast(self, tx: Transaction, tx_id: str) -> None:
        """Submit a locally built and signed transaction to the node (mempool); no acceptance wait."""
        await self._submit(tx, tx_id)

    async def block_dag_info(self) -> dict[str, Any]:
        """``get_block_dag_info`` as a dict; ``RpcUnavailableError`` if the node is down."""
        return _as_dict(await self._rpc("get_block_dag_info", lambda client: client.get_block_dag_info()))

    async def coin_supply(self) -> dict[str, Any]:
        """``get_coin_supply`` as a dict; ``RpcUnavailableError`` if the node is down."""
        return _as_dict(await self._rpc("get_coin_supply", lambda client: client.get_coin_supply()))

    async def estimate_network_hashes_per_second(self, window_size: int = 1000) -> int:
        """Estimated network hashrate in hashes per second over ``window_size`` blocks."""

        def _call(client: RpcClientProtocol) -> Any:
            return client.estimate_network_hashes_per_second({"windowSize": window_size, "startHash": None})

        response = await self._rpc("estimate_network_hashes_per_second", _call)
        value = _as_dict(response).get("networkHashesPerSecond")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RpcUnavailableError("Kaspa node returned no hashrate")
        return value

    async def balance_for_address(self, address: str) -> int:
        """Confirmed balance of ``address`` in sompi; ``RpcUnavailableError`` if the node is down."""
        response = await self._rpc(
            "get_balance_by_address", lambda client: client.get_balance_by_address({"address": address})
        )
        balance = _as_dict(response).get("balance")
        if isinstance(balance, bool) or not isinstance(balance, int) or balance < 0:
            raise RpcUnavailableError("Kaspa node returned no balance")
        return balance

    async def _drop_client(self) -> None:
        async with self._connect_lock:
            client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), self._rpc_timeout)
            except Exception as exc:
                logger.debug("ignoring disconnect error while dropping client: %s", exc)

    @staticmethod
    def _is_duplicate(message: str, tx_id: str) -> bool:
        if not DUPLICATE_PATTERN.search(message):
            return False
        mentioned = set(TX_ID_PATTERN.findall(message.lower()))
        return not mentioned or tx_id in mentioned

    @staticmethod
    def _is_transport_error(message: str) -> bool:
        lowered = message.lower()
        if "rejected transaction" in lowered:
            return False
        return any(marker in lowered for marker in TRANSPORT_MARKERS)


engine = KaspaEngine(get_settings())
