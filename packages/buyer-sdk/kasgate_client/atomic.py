"""Atomic 2-output Kaspa L1 payment for KasGate Pay stablecoin settlements (Wave 4C).

A stablecoin settlement (``POST /v1/pay/stablecoin/settlements``) answers with two outputs the buyer must pay in ONE
Kaspa L1 transaction:

* Output 1: exactly ``swap_input_sompi`` to the swap provider's ``deposit_address`` (the non-custodial swap input);
* Output 2: exactly ``protocol_fee_sompi`` to the KasGate ``treasury_address`` (the protocol fee);
* change (when any) back to the buyer, always last, never below ``min_change_sompi`` and never donated to the miner.

The gateway verifies both outputs of the submitted txid exactly (``app/swap/verifier.py``), so this module refuses,
before anything is fetched, signed or broadcast:

* amounts that are not strict positive ``int`` (``bool``, ``float``, ``str``, ``None``, ``<= 0``) or exceed u64,
  or whose sum exceeds u64, or that are below the KIP-9 output floor (``min_output_sompi``);
* addresses that are not lowercase, checksum-valid Kaspa addresses on the active network (``kaspatest:`` for
  ``kaspa:testnet-10``, ``kaspa:`` for ``kaspa:mainnet``), carry whitespace, or coincide: the deposit and the
  treasury must differ, and neither may be the buyer's own (change) address.

After signing, the built transaction is re-read and must carry the exact amounts to the exact scripts (no silent
rounding), its inputs must balance its outputs plus the network fee, and its id must match its recomputed hash.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import kaspa

from .constants import (
    DEFAULT_MAX_NETWORK_FEE_SOMPI,
    DEFAULT_MIN_CHANGE_SOMPI,
    DEFAULT_MIN_OUTPUT_SOMPI,
    MAX_INPUT_ADDRESSES,
    NETWORK_ADDRESS_PREFIX,
    NETWORK_ID,
    NETWORK_TYPE,
)
from .exceptions import (
    ConfigurationError,
    DustChangeError,
    InsufficientFundsError,
    NetworkFeeTooHighError,
    RpcError,
    TransactionBuildError,
)
from .transaction import (
    Outpoint,
    distinct_input_addresses,
    entry_amount,
    entry_outpoint,
)
from .utxo import UtxoProvider

MAX_U64 = 2**64 - 1
_ADDRESS_CHARSET = frozenset("qpzry9x8gf2tvdw0s3jn54khce6mua7l")

TransactionSubmitter = Callable[[Any], Awaitable[str]]
"""Broadcasts a signed ``kaspa.Transaction`` and returns the transaction id the node reports."""


@dataclass(frozen=True)
class AtomicTwoOutputPayment:
    """One signed (and, from ``pay_atomic_two_output``, broadcast) atomic 2-output transaction."""

    tx_id: str
    raw_tx: str
    payer_address: str
    deposit_address: str
    swap_input_sompi: int
    treasury_address: str
    protocol_fee_sompi: int
    network_fee_sompi: int
    change_sompi: int
    spent_outpoints: tuple[Outpoint, ...]
    change_entry: dict[str, Any] | None
    transaction: Any = field(default=None, repr=False, compare=False)

    @property
    def total_buyer_sompi(self) -> int:
        """What leaves the buyer's wallet for the settlement: Output 1 + Output 2 (the network fee comes on top)."""
        return self.swap_input_sompi + self.protocol_fee_sompi


def _strict_sompi(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigurationError(
            f"{label} must be an int number of sompi (got {type(value).__name__})"
        )
    if value <= 0:
        raise ConfigurationError(f"{label} must be > 0 sompi")
    if value > MAX_U64:
        raise ConfigurationError(f"{label} exceeds the u64 range of a Kaspa output")
    return value


def _strict_address(value: object, label: str, network: str) -> str:
    prefix = NETWORK_ADDRESS_PREFIX[network]
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"{label} must be a non-empty Kaspa address string")
    if value != value.strip() or any(ch.isspace() for ch in value):
        raise ConfigurationError(f"{label} must not contain whitespace")
    if value != value.lower():
        raise ConfigurationError(f"{label} must be a lowercase Kaspa address")
    head, sep, payload = value.partition(":")
    if sep != ":" or head != prefix:
        raise ConfigurationError(
            f"{label} {value!r} is not a '{prefix}:' address on {network}"
        )
    if not payload or any(ch not in _ADDRESS_CHARSET for ch in payload):
        raise ConfigurationError(f"{label} is not a valid Kaspa address")
    try:
        valid = bool(kaspa.Address.validate(value))
    except Exception:  # noqa: BLE001 - any parser failure means "not a valid address"
        valid = False
    if not valid:
        raise ConfigurationError(f"{label} has an invalid Kaspa address checksum")
    return value


def validate_atomic_two_output(
    *,
    network: str,
    deposit_address: object,
    swap_input_sompi: object,
    treasury_address: object,
    protocol_fee_sompi: object,
    payer_address: str | None = None,
    min_output_sompi: int = DEFAULT_MIN_OUTPUT_SOMPI,
    max_total_sompi: int | None = None,
) -> tuple[str, int, str, int]:
    """Fail-closed validation of the two settlement outputs. Returns ``(deposit, x, treasury, fee)``.

    Raises ``ConfigurationError`` for a bad network, address or amount, and ``TransactionBuildError`` for amounts
    below the output floor or above ``max_total_sompi``. Pure: nothing is fetched, signed or broadcast.
    """
    if network not in NETWORK_ADDRESS_PREFIX:
        raise ConfigurationError(f"unsupported network {network!r}")
    if (
        isinstance(min_output_sompi, bool)
        or not isinstance(min_output_sompi, int)
        or min_output_sompi < 1
    ):
        raise ConfigurationError("min_output_sompi must be an int >= 1")
    swap = _strict_sompi(swap_input_sompi, "swap_input_sompi")
    fee = _strict_sompi(protocol_fee_sompi, "protocol_fee_sompi")
    if swap + fee > MAX_U64:
        raise ConfigurationError(
            "swap_input_sompi + protocol_fee_sompi exceeds the u64 range"
        )
    deposit = _strict_address(deposit_address, "deposit_address", network)
    treasury = _strict_address(treasury_address, "treasury_address", network)
    if deposit == treasury:
        raise ConfigurationError(
            "deposit_address must differ from treasury_address (Output 1 != Output 2)"
        )
    if payer_address is not None:
        payer = payer_address.strip().lower()
        if deposit == payer:
            raise ConfigurationError(
                "deposit_address must not be the buyer's own address"
            )
        if treasury == payer:
            raise ConfigurationError(
                "treasury_address must not be the buyer's own address"
            )
    if swap < min_output_sompi or fee < min_output_sompi:
        raise TransactionBuildError(
            f"refusing to build outputs {swap}/{fee}: both must be >= {min_output_sompi} sompi (KIP-9 output floor)"
        )
    if max_total_sompi is not None:
        cap = _strict_sompi(max_total_sompi, "max_total_sompi")
        if swap + fee > cap:
            raise TransactionBuildError(
                f"the settlement total {swap + fee} sompi exceeds max_total_sompi {cap}; nothing was signed"
            )
    return deposit, swap, treasury, fee


def _script_of(address: str) -> tuple[int, str]:
    script = kaspa.pay_to_address_script(kaspa.Address(address))
    return int(script.version), str(script.script).lower()


def _plan(
    entries: Sequence[dict[str, Any]],
    payer: kaspa.Address,
    network: str,
    outputs: list[tuple[str, int]],
    payload: bytes | None,
) -> list[kaspa.PendingTransaction]:
    kwargs: dict[str, Any] = {
        "entries": [kaspa.UtxoEntryReference.from_dict(e) for e in entries],
        "change_address": payer,
        "network_id": kaspa.NetworkId(NETWORK_ID[network]),
        "outputs": [
            kaspa.PaymentOutput(kaspa.Address(address), amount)
            for address, amount in outputs
        ],
        "priority_fee": 0,
    }
    if payload:
        kwargs["payload"] = payload
    generator = kaspa.Generator(**kwargs)
    pending: list[kaspa.PendingTransaction] = []
    while (item := next(generator, None)) is not None:
        pending.append(item)
    return pending


def _change_of(item: kaspa.PendingTransaction) -> int:
    outputs = item.transaction.outputs
    return int(outputs[2].value) if len(outputs) > 2 else 0


def _select(
    ordered: Sequence[dict[str, Any]],
    payer: kaspa.Address,
    payer_str: str,
    network: str,
    outputs: list[tuple[str, int]],
    payload: bytes | None,
    max_network_fee_sompi: int,
    min_change_sompi: int,
) -> kaspa.PendingTransaction:
    """Smallest prefix of the largest UTXOs that yields ONE final transaction whose change is 0 or >= the floor
    (same input selection as the 402 payment builder; small change is never emitted nor donated to the miner)."""
    needed = sum(amount for _, amount in outputs)
    balance = sum(entry_amount(e) for e in ordered)
    running = 0
    count = 0
    for count, raw in enumerate(ordered, start=1):
        running += entry_amount(raw)
        if running >= needed + max_network_fee_sompi:
            break
    last_error: Exception | None = None
    while count <= len(ordered):
        chosen = list(ordered[:count])
        for candidate in (sorted(chosen, key=entry_amount), chosen):
            try:
                pending = _plan(candidate, payer, network, outputs, payload)
            except Exception as exc:
                if "Insufficient funds" in str(exc) and count == len(ordered):
                    raise InsufficientFundsError(
                        f"{payer_str} cannot fund {needed} sompi plus network fee"
                    ) from exc
                last_error = exc
                continue
            if len(pending) != 1:
                last_error = TransactionBuildError(
                    f"payment needs {len(pending)} chained transactions"
                )
                continue
            change = _change_of(pending[0])
            if 0 < change < min_change_sompi:
                last_error = DustChangeError(
                    f"change of {change} sompi is below {min_change_sompi}; adding inputs"
                )
                continue
            return pending[0]
        count += 1
    if balance - needed - max_network_fee_sompi < min_change_sompi:
        raise DustChangeError(
            f"{payer_str} holds {balance} sompi: paying {needed} sompi would leave change below {min_change_sompi} "
            "sompi. Refusing to donate it to the miner fee"
        ) from last_error
    raise TransactionBuildError(
        "payment needs several chained transactions or exceeds storage mass (fragmented UTXOs); "
        f"consolidate the wallet first ({last_error})"
    )


def build_atomic_two_output_transaction(
    *,
    private_key: kaspa.PrivateKey,
    network: str,
    utxo_entries: Sequence[dict[str, Any]],
    deposit_address: str,
    swap_input_sompi: int,
    treasury_address: str,
    protocol_fee_sompi: int,
    max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
    min_output_sompi: int = DEFAULT_MIN_OUTPUT_SOMPI,
    min_change_sompi: int = DEFAULT_MIN_CHANGE_SOMPI,
    max_total_sompi: int | None = None,
    payload: bytes | None = None,
) -> AtomicTwoOutputPayment:
    """Build and sign ONE transaction: outputs[0] = ``swap_input_sompi`` to ``deposit_address``, outputs[1] =
    ``protocol_fee_sompi`` to ``treasury_address``, outputs[2] (optional) = change to the signer. Nothing is sent."""
    if network not in NETWORK_ADDRESS_PREFIX:
        raise ConfigurationError(f"unsupported network {network!r}")
    if (
        isinstance(max_network_fee_sompi, bool)
        or not isinstance(max_network_fee_sompi, int)
        or max_network_fee_sompi < 0
    ):
        raise ConfigurationError("max_network_fee_sompi must be an int >= 0")
    if (
        isinstance(min_change_sompi, bool)
        or not isinstance(min_change_sompi, int)
        or min_change_sompi < 1
    ):
        raise ConfigurationError("min_change_sompi must be an int >= 1")
    if payload is not None and not isinstance(payload, bytes):
        raise ConfigurationError("payload must be bytes or None")
    payer = private_key.to_address(NETWORK_TYPE[network])
    payer_str = payer.to_string()
    deposit, swap, treasury, fee = validate_atomic_two_output(
        network=network,
        deposit_address=deposit_address,
        swap_input_sompi=swap_input_sompi,
        treasury_address=treasury_address,
        protocol_fee_sompi=protocol_fee_sompi,
        payer_address=payer_str,
        min_output_sompi=min_output_sompi,
        max_total_sompi=max_total_sompi,
    )
    ordered = sorted(utxo_entries, key=entry_amount, reverse=True)
    if not ordered:
        raise InsufficientFundsError(f"no spendable UTXOs for {payer_str}")
    owners = distinct_input_addresses(ordered, network)
    if owners != {payer_str}:
        raise TransactionBuildError(
            f"{len(owners)} distinct input addresses supplied; only UTXOs of {payer_str} can be signed "
            f"(the gateway rejects payments from more than {MAX_INPUT_ADDRESSES} addresses)"
        )
    needed = swap + fee
    if sum(entry_amount(e) for e in ordered) < needed:
        raise InsufficientFundsError(
            f"balance of {payer_str} is below the required {needed} sompi"
        )

    outputs = [(deposit, swap), (treasury, fee)]
    item = _select(
        ordered,
        payer,
        payer_str,
        network,
        outputs,
        payload,
        max_network_fee_sompi,
        min_change_sompi,
    )
    if item.transaction_type != "final":
        raise TransactionBuildError(
            "generator produced a batch transaction instead of a final payment"
        )
    if item.fee_amount > max_network_fee_sompi:
        raise NetworkFeeTooHighError(item.fee_amount, max_network_fee_sompi)
    try:
        item.sign([private_key], True)
    except Exception as exc:
        raise TransactionBuildError(f"signing failed: {exc}") from exc

    tx = item.transaction
    verify_atomic_layout(
        tx,
        outputs=outputs,
        payer_address=payer_str,
        min_change_sompi=min_change_sompi,
        payload=payload,
    )
    built_outputs = tx.outputs
    change_value = int(built_outputs[2].value) if len(built_outputs) == 3 else 0
    by_outpoint = {entry_outpoint(e): e for e in ordered}
    spent: list[Outpoint] = []
    input_total = 0
    for tx_input in tx.inputs:
        key = (
            str(tx_input.previous_outpoint.transaction_id),
            int(tx_input.previous_outpoint.index),
        )
        if key not in by_outpoint:
            raise TransactionBuildError(
                "transaction spends an outpoint that was not offered to the builder"
            )
        spent.append(key)
        input_total += entry_amount(by_outpoint[key])
    if input_total != swap + fee + change_value + int(item.fee_amount):
        raise TransactionBuildError(
            "inputs do not balance the two outputs, the change and the network fee exactly"
        )
    recomputed = str(kaspa.Transaction.from_dict(tx.to_dict()).finalize())
    if recomputed != tx.id:
        raise TransactionBuildError("transaction id does not match its recomputed hash")

    change_entry = None
    if change_value:
        change_entry = {
            "address": payer_str,
            "outpoint": {"transactionId": tx.id, "index": 2},
            "amount": change_value,
            "scriptPublicKey": {
                "version": 0,
                "script": built_outputs[2].script_public_key.script,
            },
            "blockDaaScore": 0,
            "isCoinbase": False,
            "covenantId": None,
        }
    return AtomicTwoOutputPayment(
        tx_id=tx.id,
        raw_tx=json.dumps(tx.to_dict()),
        payer_address=payer_str,
        deposit_address=deposit,
        swap_input_sompi=swap,
        treasury_address=treasury,
        protocol_fee_sompi=fee,
        network_fee_sompi=int(item.fee_amount),
        change_sompi=change_value,
        spent_outpoints=tuple(spent),
        change_entry=change_entry,
        transaction=tx,
    )


def verify_atomic_layout(
    tx: Any,
    *,
    outputs: Sequence[tuple[str, int]],
    payer_address: str,
    min_change_sompi: int = DEFAULT_MIN_CHANGE_SOMPI,
    payload: bytes | None = None,
) -> None:
    """Re-read a signed transaction: outputs[0] / outputs[1] carry EXACTLY the given sompi to the given addresses'
    scripts, an optional outputs[2] is change (>= ``min_change_sompi``) to the payer, and the payload matches.
    Raises ``TransactionBuildError`` on any difference (a tampered, swapped, merged or rounded output)."""
    built = tx.outputs
    if len(built) not in (2, 3):
        raise TransactionBuildError(f"unexpected output count {len(built)}")
    for index, (address, value) in enumerate(outputs):
        version, script = _script_of(address)
        out = built[index]
        if (
            int(out.value) != value
            or str(out.script_public_key.script).lower() != script
            or int(out.script_public_key.version) != version
        ):
            role = (
                "Output 1 (swap deposit)" if index == 0 else "Output 2 (protocol fee)"
            )
            raise TransactionBuildError(
                f"{role} does not carry exactly {value} sompi to {address}"
            )
    if len(built) == 3:
        if (
            str(built[2].script_public_key.script).lower()
            != _script_of(payer_address)[1]
        ):
            raise TransactionBuildError(
                "change output does not return to the payer address"
            )
        if int(built[2].value) < min_change_sompi:
            raise TransactionBuildError(
                "change output is below the minimum change floor"
            )
    if bytes.fromhex(tx.payload or "") != (payload or b""):
        raise TransactionBuildError(
            "signed transaction does not carry the expected payload"
        )
    if int(tx.version) != 0 or int(tx.gas) != 0:
        raise TransactionBuildError("only native version-0 transactions are built")
    if any(out.get("covenant") is not None for out in tx.to_dict()["outputs"]):
        raise TransactionBuildError(
            "an output carries a covenant binding; only plain outputs are built"
        )


async def broadcast_atomic_two_output(
    payment: AtomicTwoOutputPayment, submit: TransactionSubmitter
) -> str:
    """Broadcast ``payment`` with ``submit`` and require the node to report exactly its txid."""
    if payment.transaction is None:
        raise TransactionBuildError(
            "the payment carries no signed transaction to broadcast"
        )
    reported = await submit(payment.transaction)
    if (
        not isinstance(reported, str)
        or reported.strip().lower() != payment.tx_id.lower()
    ):
        raise RpcError(
            f"the node reported txid {reported!r} for the atomic payment {payment.tx_id}"
        )
    return payment.tx_id


async def pay_atomic_two_output(
    *,
    private_key: kaspa.PrivateKey,
    network: str,
    utxo_provider: UtxoProvider,
    submit: TransactionSubmitter,
    deposit_address: str,
    swap_input_sompi: int,
    treasury_address: str,
    protocol_fee_sompi: int,
    max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
    min_output_sompi: int = DEFAULT_MIN_OUTPUT_SOMPI,
    min_change_sompi: int = DEFAULT_MIN_CHANGE_SOMPI,
    max_total_sompi: int | None = None,
    payload: bytes | None = None,
) -> AtomicTwoOutputPayment:
    """Validate, fetch the signer's UTXOs, build and sign ONE atomic 2-output transaction, broadcast it and return it.

    Validation runs first and is pure, so a bad amount or address never fetches a UTXO, signs or broadcasts anything.
    Submit the returned ``tx_id`` as ``buyer_kas_txid`` to ``POST /v1/pay/stablecoin/settlements/{id}/payment``.
    ``KasGateClient.pay_atomic_two_output`` is the same flow with the client's key, UTXO ledger and node.
    """
    if network not in NETWORK_ADDRESS_PREFIX:
        raise ConfigurationError(f"unsupported network {network!r}")
    payer = private_key.to_address(NETWORK_TYPE[network]).to_string()
    validate_atomic_two_output(
        network=network,
        deposit_address=deposit_address,
        swap_input_sompi=swap_input_sompi,
        treasury_address=treasury_address,
        protocol_fee_sompi=protocol_fee_sompi,
        payer_address=payer,
        min_output_sompi=min_output_sompi,
        max_total_sompi=max_total_sompi,
    )
    entries = await utxo_provider(payer)
    payment = build_atomic_two_output_transaction(
        private_key=private_key,
        network=network,
        utxo_entries=entries,
        deposit_address=deposit_address,
        swap_input_sompi=swap_input_sompi,
        treasury_address=treasury_address,
        protocol_fee_sompi=protocol_fee_sompi,
        max_network_fee_sompi=max_network_fee_sompi,
        min_output_sompi=min_output_sompi,
        min_change_sompi=min_change_sompi,
        max_total_sompi=max_total_sompi,
        payload=payload,
    )
    await broadcast_atomic_two_output(payment, submit)
    return payment
