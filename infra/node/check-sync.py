#!/usr/bin/env python3
"""Kaspa node sync check for KasGate (Wave 4A mainnet prep): exit 0 only when the node is safe to point a gateway at.

Asks the node's wRPC Borsh endpoint for get_server_info (the same handshake the gateway's KaspaEngine runs on every
connect) and requires networkId == --network, isSynced == true and hasUtxoIndex == true.

    python3 check-sync.py --url ws://127.0.0.1:17110 --network mainnet        # on the node host / through a tunnel
    docker compose -f infra/node/docker-compose.mainnet-node.yml --profile check run --rm sync-check

Exit codes: 0 synced and correct, 1 reachable but not synced yet, 2 wrong network or no UTXO index, 3 unreachable.
Needs the kaspa Python SDK (kaspa==2.1.0, as in apps/gateway/requirements.txt).
"""

import argparse
import asyncio
import contextlib
import json
import sys
from typing import Any

EXIT_OK, EXIT_SYNCING, EXIT_WRONG, EXIT_UNREACHABLE = 0, 1, 2, 3


MAX_DAA_SCORE = 2**63 - 1


def _score(value: object) -> int | None:
    """virtualDaaScore if it is a real int in 0..2**63-1 (no bool, negative or oversized values), else None."""
    return value if type(value) is int and 0 <= value <= MAX_DAA_SCORE else None


def _normalize(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    network = value.strip().lower().removeprefix("kaspa:")
    return network or None


async def _server_info(url: str, network: str, seconds: float) -> dict[str, Any]:
    from kaspa import NetworkId, RpcClient  # imported lazily so --help works without the SDK

    client = RpcClient(url=url, encoding="borsh", network_id=NetworkId(network))
    try:
        await asyncio.wait_for(client.connect(block_async_connect=True, timeout_duration=int(seconds * 1000)), seconds)
        return dict(await asyncio.wait_for(client.get_server_info(), seconds))
    finally:
        with contextlib.suppress(Exception):  # best-effort cleanup; the check result is already decided
            await asyncio.wait_for(client.disconnect(), seconds)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="ws://127.0.0.1:17110", help="wRPC Borsh URL (mainnet default port 17110)")
    parser.add_argument("--network", default="mainnet", choices=["mainnet", "testnet-10"])
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds for connect and for the RPC call")
    args = parser.parse_args()
    try:
        info = asyncio.run(_server_info(args.url, args.network, args.timeout))
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        print(json.dumps({"ok": False, "reason": "unreachable", "url": args.url, "error": error}))
        return EXIT_UNREACHABLE
    reported = _normalize(info.get("networkId"))
    summary = {
        "url": args.url,
        "expected_network": args.network,
        "network_id": reported,
        "is_synced": info.get("isSynced"),
        "has_utxo_index": info.get("hasUtxoIndex"),
        "virtual_daa_score": _score(info.get("virtualDaaScore")),
        "server_version": info.get("serverVersion"),
    }
    if reported != args.network:
        print(json.dumps({"ok": False, "reason": "wrong_network", **summary}))
        return EXIT_WRONG
    if info.get("hasUtxoIndex") is not True:
        print(json.dumps({"ok": False, "reason": "no_utxoindex", **summary}))
        return EXIT_WRONG
    if info.get("isSynced") is not True:
        print(json.dumps({"ok": False, "reason": "syncing", **summary}))
        return EXIT_SYNCING
    print(json.dumps({"ok": True, **summary}))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
