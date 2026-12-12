"""UTXO sourcing with a local ledger.

`RpcClient.get_utxos_by_addresses` reports the confirmed UTXO set only. After a payment is accepted its inputs are
still listed until the next block and its change output is not listed yet, so back-to-back payments would double
spend. The ledger hides outpoints we already spent (or that may have been spent when a request failed ambiguously)
and adds our own unconfirmed change outputs, each for a bounded time.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import kaspa

from .constants import NETWORK_ID
from .exceptions import RpcError
from .transaction import Outpoint, entry_outpoint

UtxoProvider = Callable[[str], Awaitable[list[dict[str, Any]]]]


_URL_RE = re.compile(r"\b(?:wss?|https?)://[^\s<>)\"']+", re.IGNORECASE)


def scrub_rpc_error(exc: object, rpc_url: str | None = None) -> str:
    """A node error as a short string that can never carry a keyed RPC endpoint: the configured URL (and any other
    ws/http(s) URL in the text) becomes ``<rpc-url>`` and the text is capped at 300 characters."""
    text = str(exc)
    if rpc_url:
        text = text.replace(rpc_url, "<rpc-url>")
    text = _URL_RE.sub("<rpc-url>", text)
    return text if len(text) <= 300 else f"{text[:300]}..."


class SpentPayment(Protocol):
    """What the ledger needs from a signed payment (a 402 `BuiltPayment` or an `AtomicTwoOutputPayment`)."""

    @property
    def tx_id(self) -> str: ...

    @property
    def spent_outpoints(self) -> tuple[Outpoint, ...]: ...

    @property
    def change_entry(self) -> dict[str, Any] | None: ...


class UtxoLedger:
    def __init__(
        self, ttl_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._spent: dict[Outpoint, float] = {}
        self._change: dict[Outpoint, tuple[dict[str, Any], float]] = {}

    def _prune(self) -> None:
        now = self._clock()
        self._spent = {k: exp for k, exp in self._spent.items() if exp > now}
        self._change = {k: v for k, v in self._change.items() if v[1] > now}

    def available(self, confirmed: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._prune()
        seen: set[Outpoint] = set()
        usable: list[dict[str, Any]] = []
        for raw in confirmed:
            outpoint = entry_outpoint(raw)
            seen.add(outpoint)
            if outpoint not in self._spent:
                usable.append(raw)
        for outpoint, (entry, _) in self._change.items():
            if outpoint not in seen and outpoint not in self._spent:
                usable.append(entry)
        return usable

    def mark_spent(self, built: SpentPayment) -> None:
        """Payment accepted (or possibly accepted): hide its inputs and expose its change."""
        expiry = self._clock() + self._ttl
        for outpoint in built.spent_outpoints:
            self._spent[outpoint] = expiry
            self._change.pop(outpoint, None)
        if built.change_entry is not None:
            self._change[(built.tx_id, 2)] = (built.change_entry, expiry)

    def quarantine(self, built: SpentPayment) -> None:
        """Outcome unknown: hide the inputs but do not trust the change output."""
        expiry = self._clock() + self._ttl
        for outpoint in built.spent_outpoints:
            self._spent[outpoint] = expiry
            self._change.pop(outpoint, None)


class RpcUtxoProvider:
    """Fetches confirmed UTXOs through a lazily connected wRPC client bound to the running event loop."""

    def __init__(
        self, network: str, rpc_url: str | None, connect_timeout_ms: int = 10_000
    ) -> None:
        self._network = network
        self._rpc_url = rpc_url
        self._timeout = connect_timeout_ms
        self._rpc: kaspa.RpcClient | None = None

    async def _client(self) -> kaspa.RpcClient:
        if self._rpc is None:
            network_id = kaspa.NetworkId(NETWORK_ID[self._network])
            if self._rpc_url:
                rpc = kaspa.RpcClient(url=self._rpc_url, network_id=network_id)
            else:
                rpc = kaspa.RpcClient(resolver=kaspa.Resolver(), network_id=network_id)
            try:
                await rpc.connect(
                    timeout_duration=self._timeout,
                    retry_interval=500,
                    strategy="fallback",
                )
            except Exception as exc:  # noqa: BLE001 - re-raised as a scrubbed RpcError
                raise RpcError(f"cannot connect to a Kaspa node: {scrub_rpc_error(exc, self._rpc_url)}") from None
            self._rpc = rpc
        return self._rpc

    async def __call__(self, address: str) -> list[dict[str, Any]]:
        rpc = await self._client()
        try:
            response = await rpc.get_utxos_by_addresses({"addresses": [address]})
        except Exception as exc:  # noqa: BLE001 - re-raised as a scrubbed RpcError
            raise RpcError(f"get_utxos_by_addresses failed: {scrub_rpc_error(exc, self._rpc_url)}") from None
        return list(response["entries"])

    async def submit(self, tx: Any) -> str:
        """Broadcast a signed `kaspa.Transaction` (used by `KasGateClient.pay_atomic_two_output`); returns the txid
        the node reports."""
        rpc = await self._client()
        try:
            info = await rpc.get_server_info()
            if str(info.get("networkId")) != NETWORK_ID[self._network]:
                raise RpcError(f"refusing to broadcast: the node is not on {NETWORK_ID[self._network]}")
            result = await rpc.submit_transaction({"transaction": tx, "allowOrphan": False})
        except RpcError:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised as a scrubbed RpcError
            raise RpcError(f"submit_transaction failed: {scrub_rpc_error(exc, self._rpc_url)}") from None
        return str(result["transactionId"])

    async def aclose(self) -> None:
        if self._rpc is not None:
            rpc, self._rpc = self._rpc, None
            with contextlib.suppress(Exception):  # closing: a failed disconnect leaves nothing to recover
                await rpc.disconnect()
