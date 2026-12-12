"""60 s watcher: mark spent channels `closed` or `refunded` (by the spend's dispatch tag) and emit the event."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, Literal, Protocol

import httpx
from kaspa import ScriptPublicKey, address_from_script_public_key
from pydantic import BaseModel, ConfigDict

from app.channels.chain import ChainLookup, ChannelNode, find_utxo
from app.channels.covenant import CLOSE_DISPATCH_TAG, NETWORK_BYTE, REFUND_DISPATCH_TAG, as_binary
from app.payments import RpcUnavailableError

logger = logging.getLogger(__name__)

WATCH_INTERVAL_SECONDS: Final = 60.0
SpendKind = Literal["closed", "refunded"]


class OpenChannelRef(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    covenant_id: str
    funding_tx_id: str
    output_index: int
    script_public_key: str
    last_settled_sompi: int


class ChannelStore(Protocol):
    """Persistence seam 03 implements over the `channels` table."""

    async def list_open_channels(self) -> Sequence[OpenChannelRef]: ...

    async def mark_channel_spent(self, covenant_id: str, status: SpendKind, close_tx_id: str) -> bool:
        """Set status/close_tx_id if the row is still `open`; return whether it changed."""
        ...


ChannelEventHook = Callable[[str, Mapping[str, Any]], Awaitable[None]]
"""`(event_type, data)`; 03 wires it to `app.webhooks` (e.g. `enqueue_event`) under whatever name they choose."""


def _pushes(script: bytes) -> list[bytes]:
    """Data pushes of a signature script (push-only by consensus); `ValueError` on any non-push opcode."""
    out: list[bytes] = []
    i = 0
    while i < len(script):
        op = script[i]
        i += 1
        if op == 0x00:
            out.append(b"")
            continue
        if 0x51 <= op <= 0x60:
            out.append(bytes([op - 0x50]))
            continue
        if op == 0x4F:
            out.append(b"\x81")
            continue
        if 0x01 <= op <= 0x4B:
            size = op
        elif op in (0x4C, 0x4D, 0x4E):
            width = {0x4C: 1, 0x4D: 2, 0x4E: 4}[op]
            if i + width > len(script):
                raise ValueError("truncated push length")
            size = int.from_bytes(script[i : i + width], "little")
            i += width
        else:
            raise ValueError(f"non-push opcode 0x{op:02x}")
        if i + size > len(script):
            raise ValueError("truncated push")
        out.append(script[i : i + size])
        i += size
    return out


def classify_spend(signature_script_hex: str) -> SpendKind | None:
    """The entrypoint is the push right before the redeem script: close tag -> closed, refund tag -> refunded."""
    try:
        pushes = _pushes(bytes.fromhex(signature_script_hex))
    except ValueError:
        return None
    if len(pushes) < 2:
        return None
    tag = pushes[-2]
    if tag == CLOSE_DISPATCH_TAG:
        return "closed"
    if tag == REFUND_DISPATCH_TAG:
        return "refunded"
    return None


_SDK_NETWORK: Final = {NETWORK_BYTE: "testnet", 0x01: "mainnet"}


def _address(script_public_key_hex: str, network: int = NETWORK_BYTE) -> str:
    """Address of a funding SPK on `network` (`kaspatest:` by default, `kaspa:` for 0x01)."""
    raw = bytes.fromhex(script_public_key_hex)
    spk = ScriptPublicKey(int.from_bytes(raw[:2], "big"), as_binary(raw[2:]))
    return str(address_from_script_public_key(spk, _SDK_NETWORK[network]).to_string())


async def watch_once(
    node: ChannelNode,
    lookup: ChainLookup,
    store: ChannelStore,
    hook: ChannelEventHook,
    *,
    network: int = NETWORK_BYTE,
) -> int:
    """One pass over open channels; returns how many changed state. Node/API failures skip to the next pass."""
    changed = 0
    for channel in await store.list_open_channels():
        address = _address(channel.script_public_key, network)
        try:
            entries = await node.utxos_for_address(address)
        except RpcUnavailableError:
            logger.warning("channel watcher: node unavailable, skipping this pass")
            return changed
        if find_utxo(entries, channel.funding_tx_id, channel.output_index) is not None:
            continue
        try:
            spend = await lookup.spending_tx(address, channel.funding_tx_id, channel.output_index)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("channel watcher: spend lookup failed for %s: %s", channel.covenant_id, exc)
            continue
        if spend is None:
            continue
        kind = classify_spend(spend.signature_script)
        if kind is None:
            logger.error("channel watcher: unrecognised spend %s of %s", spend.tx_id, channel.covenant_id)
            continue
        if not await store.mark_channel_spent(channel.covenant_id, kind, spend.tx_id):
            continue
        changed += 1
        if kind == "closed":
            await hook(
                "channel.closed",
                {
                    "channel_id": channel.covenant_id,
                    "close_tx_id": spend.tx_id,
                    "last_settled_sompi": channel.last_settled_sompi,
                },
            )
        else:
            await hook("channel.refunded", {"channel_id": channel.covenant_id, "close_tx_id": spend.tx_id})
    return changed


async def run_channel_watcher(
    node: ChannelNode,
    lookup: ChainLookup,
    store: ChannelStore,
    hook: ChannelEventHook,
    interval: float = WATCH_INTERVAL_SECONDS,
    *,
    network: int = NETWORK_BYTE,
) -> None:
    """Background loop started from the app lifespan when CHANNELS_ENABLED; cancel the task to stop it.

    `network`: channel network byte (0x02 testnet-10 default; 0x01 only on a gated-on mainnet gateway).
    The main.py lifespan call does not pass it yet: that wiring is deferred until config.py enables mainnet channels."""
    while True:
        try:
            await watch_once(node, lookup, store, hook, network=network)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("channel watcher pass failed")
        await asyncio.sleep(interval)
