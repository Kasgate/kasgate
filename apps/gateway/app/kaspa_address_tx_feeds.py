"""Paginated Kaspa address transaction history and transaction counts from the public Kaspa API."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Final

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.config import NETWORK_ADDRESS_PREFIX, get_settings
from app.deps import get_http_client
from app.feeds import PUBLIC_API_BY_NETWORK, require_feed_secret
from app.kaspa_types import validate_kaspa_address

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

UPSTREAM_TIMEOUT_SECONDS: Final = 8.0
MAX_LIMIT: Final = 50
MAX_OFFSET: Final = 10_000
MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024
_TXID = re.compile(r"^[0-9a-f]{64}$")
_DIGITS = re.compile(r"^[0-9]{1,19}$")


def _unexpected() -> HTTPException:
    return HTTPException(status_code=502, detail="Kaspa address source returned an unexpected reply")


def _validated(request: Request, address: str, allowed: set[str]) -> tuple[str, str, str]:
    keys = [key for key, _ in request.query_params.multi_items()]
    if set(keys) - allowed or len(keys) != len(set(keys)):
        raise HTTPException(status_code=422, detail="unsupported or duplicate query parameter")
    network = get_settings().kaspa_network
    base = PUBLIC_API_BY_NETWORK.get(network)
    if base is None:
        raise HTTPException(status_code=503, detail="no public Kaspa API is configured for this network")
    prefix = NETWORK_ADDRESS_PREFIX[network]
    try:
        canonical = validate_kaspa_address(address, network)
        if canonical != address or not address.startswith(f"{prefix}:"):
            raise ValueError("non canonical address")
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail=f"address must be a valid Kaspa address with the '{prefix}:' prefix"
        ) from exc
    return canonical, network, base


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, str] | None = None) -> Any:
    try:
        async with asyncio.timeout(UPSTREAM_TIMEOUT_SECONDS):
            async with client.stream(
                "GET",
                url,
                params=params,
                timeout=UPSTREAM_TIMEOUT_SECONDS,
                follow_redirects=False,
                headers={"Accept": "application/json", "User-Agent": "KasGate-UtilityFeed/1.0"},
            ) as response:
                if response.status_code == 404:
                    raise HTTPException(status_code=404, detail="address not found")
                if response.status_code == 429:
                    raise HTTPException(status_code=503, detail="Kaspa address source is busy; try again later")
                if response.status_code != 200:
                    raise HTTPException(status_code=502, detail="Kaspa address source is unavailable")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise _unexpected()
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(status_code=504, detail="Kaspa address source did not answer in time") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise HTTPException(status_code=502, detail="Kaspa address source is unavailable") from exc
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise _unexpected() from exc


def _nonnegative(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("invalid integer")
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value)
    raise ValueError("invalid integer")


def _optional_int(value: Any) -> int | None:
    return None if value is None else _nonnegative(value)


def _summary(item: Any, address: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("invalid transaction")
    txid = item.get("transaction_id")
    if not isinstance(txid, str) or not _TXID.fullmatch(txid):
        raise ValueError("invalid transaction id")
    accepted = item.get("is_accepted")
    if not isinstance(accepted, bool):
        raise ValueError("invalid acceptance")
    inputs = item.get("inputs")
    outputs = item.get("outputs")
    inputs = [] if inputs is None else inputs
    outputs = [] if outputs is None else outputs
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        raise ValueError("invalid transaction entries")
    sent = 0
    received = 0
    for entry in inputs:
        if not isinstance(entry, dict):
            raise ValueError("invalid input")
        if entry.get("previous_outpoint_address") == address and entry.get("previous_outpoint_amount") is not None:
            sent += _nonnegative(entry["previous_outpoint_amount"])
    for entry in outputs:
        if not isinstance(entry, dict):
            raise ValueError("invalid output")
        if entry.get("script_public_key_address") == address:
            received += _nonnegative(entry.get("amount"))
    block = item.get("accepting_block_hash")
    return {
        "txid": txid,
        "is_accepted": accepted,
        "block_time": _optional_int(item.get("block_time")),
        "accepting_block_hash": block if isinstance(block, str) and block else None,
        "inputs_count": len(inputs),
        "outputs_count": len(outputs),
        "sent_sompi": sent,
        "received_sompi": received,
    }


@router.get("/kaspa-address-txs", dependencies=[Depends(require_feed_secret)])
async def kaspa_address_txs(
    request: Request,
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    address: Annotated[str, Query(min_length=1, max_length=128)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 10,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> dict[str, Any]:
    canonical, network, base = _validated(request, address, {"address", "limit", "offset"})
    payload = await _get(
        client,
        f"{base}/addresses/{canonical}/full-transactions",
        {
            # One extra record tells the caller whether another page exists.
            "limit": str(limit + 1),
            "offset": str(offset),
            "fields": "transaction_id,block_time,is_accepted,accepting_block_hash,inputs,outputs",
            "resolve_previous_outpoints": "light",
        },
    )
    if not isinstance(payload, list):
        raise _unexpected()
    try:
        transactions = [_summary(item, canonical) for item in payload[:limit]]
    except ValueError as exc:
        raise _unexpected() from exc
    has_more = len(payload) > limit
    next_offset = offset + limit if has_more and offset + limit <= MAX_OFFSET else None
    return {
        "network": network,
        "address": canonical,
        "transactions": transactions,
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": next_offset,
        "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


@router.get("/kaspa-address-tx-count", dependencies=[Depends(require_feed_secret)])
async def kaspa_address_tx_count(
    request: Request,
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    address: Annotated[str, Query(min_length=1, max_length=128)],
) -> dict[str, Any]:
    canonical, network, base = _validated(request, address, {"address"})
    payload = await _get(client, f"{base}/addresses/{canonical}/transactions-count")
    if not isinstance(payload, dict):
        raise _unexpected()
    total = payload.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise _unexpected()
    return {
        "network": network,
        "address": canonical,
        "transaction_count": total,
        "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
