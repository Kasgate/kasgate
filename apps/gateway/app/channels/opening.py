"""`POST /v1/channels`: recompile the expected script and verify the funding output on chain."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Final

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.channels.chain import ChainLookup, ChannelNode, find_utxo
from app.channels.covenant import (
    MAINNET_NETWORK_BYTE,
    MIN_CAPACITY_SOMPI,
    NETWORK_BYTE,
    p2sh_address,
    p2sh_script_public_key,
    redeem_script,
)
from app.channels.errors import ChannelError
from app.channels.params import ChannelParamsOut
from app.channels.voucher import MAX_SCRIPT_INT, ZERO_COVENANT_ID
from app.payments import RpcUnavailableError

OPEN_WAIT_SECONDS: Final = 30.0
OPEN_POLL_SECONDS: Final = 2.0
_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid")

Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ChannelOpenIn(BaseModel):
    model_config = _STRICT

    slug: Annotated[str, Field(min_length=1, max_length=64)]
    funding_txid: Hex32
    output_index: Annotated[int, Field(ge=0, le=2**32 - 1)]
    buyer_pubkey: Hex32
    capacity_sompi: Annotated[int, Field(ge=1, le=MAX_SCRIPT_INT)]
    # kasgate-private-402-v1 (Phase 4A PR 3): the merchant_pubkey of the channel params the buyer compiled. Required
    # for a Private 402 endpoint (each params handout derives a fresh per-channel key); optional otherwise, and then
    # it must equal the endpoint's static merchant key.
    merchant_pubkey: Hex32 | None = None


class VerifiedOpen(BaseModel):
    model_config = _STRICT

    covenant_id: Hex32
    open_daa: Annotated[int, Field(ge=0)]
    capacity_sompi: int
    script_public_key: str
    merchant_pubkey: Hex32


def expected_script_public_key(params: ChannelParamsOut, buyer_pubkey: bytes) -> bytes:
    """P2SH script public key (u16 BE version || script) of the channel compiled from the pinned source."""
    return p2sh_script_public_key(_redeem(params, buyer_pubkey))


def channel_address(params: ChannelParamsOut, buyer_pubkey: bytes) -> str:
    return p2sh_address(_redeem(params, buyer_pubkey), network_byte(params))


def network_byte(params: ChannelParamsOut) -> int:
    """Channel network byte of the params the buyer compiled (0x02 testnet-10; 0x01 only on a gated-on mainnet)."""
    return MAINNET_NETWORK_BYTE if params.network == "mainnet" else NETWORK_BYTE


def _redeem(params: ChannelParamsOut, buyer_pubkey: bytes) -> bytes:
    return redeem_script(
        buyer_pubkey,
        bytes.fromhex(params.merchant_pubkey),
        params.treasury_address,
        params.timeout_daa,
        network_byte(params),
    )


async def verify_open(
    node: ChannelNode,
    lookup: ChainLookup,
    params: ChannelParamsOut,
    body: ChannelOpenIn,
    *,
    wait_seconds: float = OPEN_WAIT_SECONDS,
    poll_seconds: float = OPEN_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> VerifiedOpen:
    """Exact script match + exact amount + covenant id + >= 1 confirmation (the output is in the node's UTXO index,
    which only holds outputs of accepted transactions). Waits up to `wait_seconds`, else 409 `not_found_retry`."""
    if body.capacity_sompi < MIN_CAPACITY_SOMPI:
        raise ChannelError("below_min_capacity", 422, f"capacity must be at least {MIN_CAPACITY_SOMPI} sompi")
    buyer = bytes.fromhex(body.buyer_pubkey)
    expected = expected_script_public_key(params, buyer).hex()
    address = channel_address(params, buyer)
    deadline = clock() + wait_seconds
    while True:
        try:
            found = find_utxo(await node.utxos_for_address(address), body.funding_txid, body.output_index)
        except RpcUnavailableError:
            found = None
        if found is not None:
            if found.script_public_key != expected:
                raise ChannelError("script_mismatch", 422, "funding output script differs from the expected channel")
            if found.amount_sompi != body.capacity_sompi:
                raise ChannelError("amount_mismatch", 422, "funding output amount differs from capacity_sompi")
            if found.covenant_id is None or found.covenant_id == ZERO_COVENANT_ID.hex():
                raise ChannelError("no_covenant_id", 422, "funding output carries no (or an all-zero) covenant id")
            return VerifiedOpen(
                covenant_id=found.covenant_id,
                open_daa=found.block_daa_score,
                capacity_sompi=found.amount_sompi,
                script_public_key=expected,
                merchant_pubkey=params.merchant_pubkey,
            )
        if clock() >= deadline:
            break
        await sleep(poll_seconds)
    await _diagnose_missing(lookup, body, expected)
    raise ChannelError("not_found_retry", 409, "funding output not confirmed yet; retry shortly")


async def _diagnose_missing(lookup: ChainLookup, body: ChannelOpenIn, expected: str) -> None:
    """If the funding output exists elsewhere (wrong script), fail fast with 422 instead of an endless 409."""
    try:
        output = await lookup.funding_output(body.funding_txid, body.output_index)
    except (httpx.HTTPError, ValueError):
        return
    if output is not None and output.script_public_key != expected:
        raise ChannelError("script_mismatch", 422, "funding output script differs from the expected channel")
