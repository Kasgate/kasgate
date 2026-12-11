"""Read-only chain access for channels: the node's UTXO index plus the public TN10 REST API for tx lookups.

Nothing here builds, signs or submits a transaction.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol

import httpx
from pydantic import BaseModel, ConfigDict

PUBLIC_API_BASE: Final = "https://api-tn10.kaspa.org"
SPEND_LOOKUP_LIMIT: Final = 50


class ChannelNode(Protocol):
    """Subset of `KaspaEngine` the channel code uses."""

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]: ...

    async def virtual_daa_score(self) -> int: ...


class FundingOutput(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    script_public_key: str
    amount_sompi: int


class SpendingTx(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    tx_id: str
    signature_script: str


class ChainLookup(Protocol):
    """Transaction lookups the node's UTXO index can't answer (the node runs without a tx index)."""

    async def funding_output(self, tx_id: str, index: int) -> FundingOutput | None: ...

    async def spending_tx(self, address: str, tx_id: str, index: int) -> SpendingTx | None: ...


class UtxoIndex(Protocol):
    """The gateway's own node UTXO index (``KaspaEngine.utxos_for_address``): only unspent outputs are listed."""

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]: ...


class UtxoView(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    tx_id: str
    index: int
    amount_sompi: int
    script_public_key: str
    block_daa_score: int
    covenant_id: str | None


def _spk_hex(value: object) -> str:
    """Serialized script public key hex (u16 BE version || script) from any RPC/SDK form."""
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, Mapping):
        version, script = value.get("version"), value.get("script")
    else:
        version, script = getattr(value, "version", None), getattr(value, "script", None)
    if not isinstance(version, int) or isinstance(version, bool) or not isinstance(script, str):
        raise ValueError("malformed scriptPublicKey")
    return version.to_bytes(2, "big").hex() + script.lower()


def _int(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("expected an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError("expected an integer")


def utxo_view(entry: Mapping[str, Any]) -> UtxoView:
    """Normalize one `get_utxos_by_addresses` entry; `ValueError` if malformed."""
    outpoint, utxo = entry.get("outpoint"), entry.get("utxoEntry")
    if not isinstance(outpoint, Mapping) or not isinstance(utxo, Mapping):
        raise ValueError("malformed UTXO entry")
    tx_id = outpoint.get("transactionId")
    covenant = utxo.get("covenantId")
    if not isinstance(tx_id, str):
        raise ValueError("malformed outpoint")
    return UtxoView(
        tx_id=tx_id.lower(),
        index=_int(outpoint.get("index")),
        amount_sompi=_int(utxo.get("amount")),
        script_public_key=_spk_hex(utxo.get("scriptPublicKey")),
        block_daa_score=_int(utxo.get("blockDaaScore")),
        covenant_id=str(covenant).lower() if covenant else None,
    )


def find_utxo(entries: Sequence[Mapping[str, Any]], tx_id: str, index: int) -> UtxoView | None:
    for entry in entries:
        try:
            view = utxo_view(entry)
        except ValueError:
            continue
        if view.tx_id == tx_id and view.index == index:
            return view
    return None


async def unspent_output(node: UtxoIndex, address: str, tx_id: str, index: int) -> UtxoView | None:
    """The outpoint as it sits in the node's UTXO index right now; ``None`` once it is spent (or never existed).

    Read-only. Node failures propagate (callers fail closed).
    """
    return find_utxo(await node.utxos_for_address(address), tx_id.lower(), index)


class PublicApiLookup:
    """`ChainLookup` backed by the public TN10 REST API (read-only GETs)."""

    def __init__(self, client: httpx.AsyncClient, base_url: str = PUBLIC_API_BASE) -> None:
        self._client = client
        self._base = base_url.rstrip("/")

    async def funding_output(self, tx_id: str, index: int) -> FundingOutput | None:
        response = await self._client.get(
            f"{self._base}/transactions/{tx_id}", params={"inputs": "false", "outputs": "true"}
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("is_accepted") is not True:
            return None
        for output in body.get("outputs") or []:
            if isinstance(output, dict) and _int(output.get("index")) == index:
                script = output.get("script_public_key")
                if not isinstance(script, str):
                    return None
                return FundingOutput(script_public_key="0000" + script.lower(), amount_sompi=_int(output.get("amount")))
        return None

    async def spending_tx(self, address: str, tx_id: str, index: int) -> SpendingTx | None:
        response = await self._client.get(
            f"{self._base}/addresses/{address}/full-transactions",
            params={"limit": str(SPEND_LOOKUP_LIMIT), "resolve_previous_outpoints": "no"},
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, list):
            return None
        for tx in body:
            if not isinstance(tx, dict) or tx.get("is_accepted") is not True:
                continue
            for item in tx.get("inputs") or []:
                if (
                    isinstance(item, dict)
                    and item.get("previous_outpoint_hash") == tx_id
                    and _int(item.get("previous_outpoint_index")) == index
                    and isinstance(item.get("signature_script"), str)
                    and isinstance(tx.get("transaction_id"), str)
                ):
                    return SpendingTx(tx_id=tx["transaction_id"], signature_script=item["signature_script"])
        return None
