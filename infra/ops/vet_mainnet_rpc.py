#!/usr/bin/env python3
"""Read-only preflight for pinned public Kaspa mainnet wRPC (Borsh, TLS) endpoints.

Run it at cutover (and whenever the pinned list changes) from an environment that has the ``kaspa`` Python SDK,
for example the gateway image or its virtualenv:

    python infra/ops/vet_mainnet_rpc.py wss://node-a.example/kaspa/mainnet/wrpc/borsh wss://node-b.example/...
    python infra/ops/vet_mainnet_rpc.py --from-env          # KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS
    python infra/ops/vet_mainnet_rpc.py --resolver 12        # also sample 12 Resolver picks (discovery only)

For every endpoint it opens one Borsh wRPC connection and runs only read-only calls (get_server_info,
get_block_dag_info), then disconnects. An endpoint PASSES when:

* the URL is wss:// (TLS);
* networkId is mainnet (kaspa:mainnet);
* isSynced is exactly true and hasUtxoIndex is exactly true;
* its virtual DAA score is within --max-lag of the highest score seen across the checked endpoints;
* connect and the median RPC round trip are under --max-connect-ms / --max-rpc-ms;
* the disconnect completes cleanly.

Exit status: 0 when at least --require endpoints pass, 1 otherwise, 2 on bad arguments. Output never contains
credentials or query strings: URLs are printed as scheme://host[:port]/path only. Nothing is submitted, signed or
broadcast, and no key or address is needed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_PINGS = 5
DEFAULT_MAX_LAG = 600  # DAA score units (10 BPS: about one minute)
DEFAULT_MAX_CONNECT_MS = 3000.0
DEFAULT_MAX_RPC_MS = 1000.0


def redact(url: str) -> str:
    """scheme://host[:port]/path, without userinfo, query or fragment."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable url>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def normalize_network(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip().lower().removeprefix("kaspa:") or None


@dataclass
class Result:
    url: str
    ok: bool = False
    tls: bool = False
    network_id: str | None = None
    is_synced: bool | None = None
    has_utxo_index: bool | None = None
    server_version: str | None = None
    virtual_daa_score: int | None = None
    connect_ms: float | None = None
    rpc_ms_median: float | None = None
    clean_disconnect: bool = False
    problems: list[str] = field(default_factory=list)


async def vet(url: str, *, timeout_s: float, pings: int) -> Result:
    from kaspa import RpcClient  # imported lazily so --help works without the SDK

    result = Result(url=redact(url), tls=url.strip().lower().startswith("wss://"))
    if not result.tls:
        result.problems.append("not wss:// (TLS required for a public node)")
    client = RpcClient(url=url.strip(), encoding="borsh", network_id="mainnet")
    started = time.perf_counter()
    try:
        await asyncio.wait_for(
            client.connect(block_async_connect=True, strategy="fallback", timeout_duration=int(timeout_s * 1000)),
            timeout_s * 1.25,
        )
    except Exception as exc:  # noqa: BLE001 - every connect failure is reported the same way
        result.problems.append(f"connect failed: {type(exc).__name__}")
        return result
    result.connect_ms = round((time.perf_counter() - started) * 1000, 1)
    try:
        info: dict[str, Any] = await asyncio.wait_for(client.get_server_info(), timeout_s)
        result.network_id = normalize_network(info.get("networkId"))
        result.is_synced = info.get("isSynced") is True
        result.has_utxo_index = info.get("hasUtxoIndex") is True
        version = info.get("serverVersion")
        result.server_version = version if isinstance(version, str) else None
        samples: list[float] = []
        for _ in range(max(1, pings)):
            t0 = time.perf_counter()
            dag: dict[str, Any] = await asyncio.wait_for(client.get_block_dag_info(), timeout_s)
            samples.append((time.perf_counter() - t0) * 1000)
            score = dag.get("virtualDaaScore")
            if type(score) is int:
                result.virtual_daa_score = score
        result.rpc_ms_median = round(statistics.median(samples), 1)
    except Exception as exc:  # noqa: BLE001
        result.problems.append(f"rpc failed: {type(exc).__name__}")
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout_s)
            result.clean_disconnect = True
        except Exception as exc:  # noqa: BLE001
            result.problems.append(f"disconnect failed: {type(exc).__name__}")
    return result


def judge(results: list[Result], *, max_lag: int, max_connect_ms: float, max_rpc_ms: float) -> None:
    scores = [r.virtual_daa_score for r in results if r.virtual_daa_score is not None]
    best = max(scores) if scores else None
    for r in results:
        if r.network_id is not None and r.network_id != "mainnet":
            r.problems.append(f"networkId is {r.network_id!r}, not mainnet")
        if r.connect_ms is not None:
            if r.is_synced is not True:
                r.problems.append("isSynced is not true")
            if r.has_utxo_index is not True:
                r.problems.append("hasUtxoIndex is not true")
            if r.connect_ms > max_connect_ms:
                r.problems.append(f"connect {r.connect_ms} ms > {max_connect_ms:g} ms")
            if r.virtual_daa_score is None and not r.problems:
                r.problems.append("no virtual DAA score")
        if r.rpc_ms_median is not None and r.rpc_ms_median > max_rpc_ms:
            r.problems.append(f"median rpc {r.rpc_ms_median} ms > {max_rpc_ms:g} ms")
        if best is not None and r.virtual_daa_score is not None and best - r.virtual_daa_score > max_lag:
            r.problems.append(f"virtual DAA score lags the best endpoint by {best - r.virtual_daa_score}")
        r.ok = not r.problems


async def resolver_urls(count: int, timeout_s: float) -> list[str]:
    from kaspa import Resolver

    resolver = Resolver()
    found: dict[str, None] = {}
    for _ in range(count):
        try:
            node = await asyncio.wait_for(resolver.get_node("borsh", "mainnet"), timeout_s)
        except Exception as exc:  # noqa: BLE001 - a failed pick is reported and skipped
            print(f"resolver pick failed: {type(exc).__name__}", file=sys.stderr)
            continue
        url = node.get("url") if isinstance(node, dict) else None
        if isinstance(url, str):
            found[url] = None
    return list(found)


def env_urls() -> list[str]:
    primary = os.environ.get("KASPA_RPC_URL", "").strip()
    fallbacks = [item.strip() for item in os.environ.get("KASPA_RPC_FALLBACK_URLS", "").split(",") if item.strip()]
    return [url for url in [primary, *fallbacks] if url]


def positive(kind: Callable[[str], float]) -> Callable[[str], float]:
    def parse(text: str) -> float:
        try:
            value = kind(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be a number") from exc
        if not math.isfinite(value) or value <= 0:
            raise argparse.ArgumentTypeError("must be a finite number > 0")
        return value

    return parse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only preflight of Kaspa mainnet wRPC Borsh endpoints.")
    parser.add_argument("urls", nargs="*", help="wss:// wRPC Borsh endpoints to check")
    parser.add_argument("--from-env", action="store_true", help="also check KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS")
    parser.add_argument("--resolver", type=int, default=0, metavar="N", help="also check N public Resolver picks")
    parser.add_argument("--timeout", type=positive(float), default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--pings", type=positive(int), default=DEFAULT_PINGS)
    parser.add_argument("--max-lag", type=positive(int), default=DEFAULT_MAX_LAG)
    parser.add_argument("--max-connect-ms", type=positive(float), default=DEFAULT_MAX_CONNECT_MS)
    parser.add_argument("--max-rpc-ms", type=positive(float), default=DEFAULT_MAX_RPC_MS)
    parser.add_argument("--require", type=positive(int), default=3, help="endpoints that must pass (default 3)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)

    if args.resolver < 0:
        parser.error("--resolver must be >= 0")
    urls = list(dict.fromkeys([*args.urls, *(env_urls() if args.from_env else [])]))
    if args.resolver:
        urls = list(dict.fromkeys([*urls, *asyncio.run(resolver_urls(args.resolver, args.timeout))]))
    if not urls:
        parser.error("no endpoints given (pass URLs, --from-env or --resolver N)")

    async def run_all() -> list[Result]:
        return list(await asyncio.gather(*(vet(url, timeout_s=args.timeout, pings=int(args.pings)) for url in urls)))

    results = asyncio.run(run_all())
    judge(results, max_lag=int(args.max_lag), max_connect_ms=args.max_connect_ms, max_rpc_ms=args.max_rpc_ms)
    passed = sum(r.ok for r in results)
    if args.json:
        report = {"passed": passed, "required": int(args.require), "results": [asdict(r) for r in results]}
        print(json.dumps(report, indent=2))
    else:
        for r in sorted(results, key=lambda item: (not item.ok, item.rpc_ms_median or 1e9)):
            verdict = "PASS" if r.ok else "FAIL"
            print(
                f"{verdict} {r.url} network={r.network_id} synced={r.is_synced} utxoindex={r.has_utxo_index} "
                f"daa={r.virtual_daa_score} connect_ms={r.connect_ms} rpc_ms={r.rpc_ms_median} "
                f"version={r.server_version} disconnect={'clean' if r.clean_disconnect else 'n/a'}"
                + (f" problems={'; '.join(r.problems)}" if r.problems else "")
            )
        print(f"{passed}/{len(results)} endpoints passed (need {int(args.require)})")
    return 0 if passed >= args.require else 1


if __name__ == "__main__":
    sys.exit(main())
