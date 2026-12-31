"""Idempotent registration helper for the Kaspa L1 and KCC-20 pay per call directory endpoints.

Registers the endpoints on any KasGate gateway (Testnet 10 or Mainnet) at 60,000,000 sompi (0.6 KAS)
using the shared FEED_SECRET upstream header pattern. On Mainnet, kcc20-decode is skipped automatically
so Mainnet only lists live endpoints.

Usage:
    python scripts/register_kaspa_l1_apis.py \
        --gateway-url https://api.kasgate.app \
        --api-key kg_live_... \
        --feed-secret "$FEED_SECRET" \
        --network kaspa:mainnet
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

PRICE_SOMPI = 60_000_000
CATEGORY = "kaspa"
FREE_TRIAL_CALLS = 1
TESTNET_10_NETWORK = "kaspa:testnet-10"
MAINNET_NETWORK = "kaspa:mainnet"
SUPPORTED_NETWORKS = (TESTNET_10_NETWORK, MAINNET_NETWORK)


@dataclass(frozen=True)
class KaspaL1ApiSpec:
    slug: str
    title: str
    category: str
    price_sompi: int
    internal_path: str
    description: str
    testnet_only: bool = False


KASPA_L1_API_SPECS: tuple[KaspaL1ApiSpec, ...] = (
    KaspaL1ApiSpec(
        slug="kaspa-utxos",
        title="Kaspa Address UTXO Inspector",
        category=CATEGORY,
        price_sompi=PRICE_SOMPI,
        internal_path="/internal/feeds/kaspa-utxos",
        description=(
            "Inspect confirmed and unconfirmed UTXOs, confirmation depths, and spendable sompi for a Kaspa address."
        ),
        testnet_only=False,
    ),
    KaspaL1ApiSpec(
        slug="kaspa-tx-decode",
        title="Kaspa L1 Transaction Decoder",
        category=CATEGORY,
        price_sompi=PRICE_SOMPI,
        internal_path="/internal/feeds/kaspa-tx-decode",
        description=(
            "Decode a Kaspa L1 transaction with inputs, outputs, fee breakdown, confirmation status, "
            "and payload summary."
        ),
        testnet_only=False,
    ),
    KaspaL1ApiSpec(
        slug="kcc20-decode",
        title="Kaspa KCC20 Token Payload Decoder",
        category=CATEGORY,
        price_sompi=PRICE_SOMPI,
        internal_path="/internal/feeds/kcc20-decode",
        description="Decode Testnet 10 KCC20 token operations and structured payload fields from a Kaspa transaction.",
        testnet_only=True,
    ),
    KaspaL1ApiSpec(
        slug="kaspa-address-txs",
        title="Kaspa Address Transaction History",
        category=CATEGORY,
        price_sompi=PRICE_SOMPI,
        internal_path="/internal/feeds/kaspa-address-txs",
        description=(
            "List transactions for a Kaspa address, newest first. Query params: address (required), "
            "limit (1..50, default 10), offset (0..10000, default 0)."
        ),
        testnet_only=False,
    ),
    KaspaL1ApiSpec(
        slug="kaspa-address-tx-count",
        title="Kaspa Address Transaction Count",
        category=CATEGORY,
        price_sompi=PRICE_SOMPI,
        internal_path="/internal/feeds/kaspa-address-tx-count",
        description="Count the transactions associated with a Kaspa address. Query params: address (required).",
        testnet_only=False,
    ),
)

HttpFn = Callable[[str, str, str, dict[str, Any] | None], tuple[int, Any]]


def specs_for_network(network: str) -> tuple[KaspaL1ApiSpec, ...]:
    if network not in SUPPORTED_NETWORKS:
        raise ValueError(f"Unsupported network '{network}'; expected one of: {', '.join(SUPPORTED_NETWORKS)}")
    if network == TESTNET_10_NETWORK:
        return KASPA_L1_API_SPECS
    return tuple(spec for spec in KASPA_L1_API_SPECS if not spec.testnet_only)


def _default_http(
    method: str,
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Refusing non HTTP URL: {url}")
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "KasGate-KaspaL1-Registrar/1.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Refusing non HTTP URL: {url}")
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parts.hostname, parts.port, timeout=20)
    try:
        conn.request(method, target, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw
    return resp.status, parsed


def build_create_payload(spec: KaspaL1ApiSpec, *, gateway_url: str, feed_secret: str) -> dict[str, Any]:
    base = gateway_url.rstrip("/")
    return {
        "slug": spec.slug,
        "upstream_url": f"{base}{spec.internal_path}",
        "price_sompi": spec.price_sompi,
        "pricing_mode": "kas",
        "allowed_methods": ["GET"],
        "is_public_listed": True,
        "free_trial_calls": FREE_TRIAL_CALLS,
        "title": spec.title,
        "category": spec.category,
        "description": spec.description,
        "upstream_auth_header": "X-KasGate-Feed-Secret",
        "upstream_auth_value": feed_secret,
    }


def build_update_payload(spec: KaspaL1ApiSpec, *, gateway_url: str, feed_secret: str) -> dict[str, Any]:
    base = gateway_url.rstrip("/")
    return {
        "upstream_url": f"{base}{spec.internal_path}",
        "price_sompi": spec.price_sompi,
        "is_public_listed": True,
        "free_trial_calls": FREE_TRIAL_CALLS,
        "title": spec.title,
        "category": spec.category,
        "description": spec.description,
        "upstream_auth_header": "X-KasGate-Feed-Secret",
        "upstream_auth_value": feed_secret,
    }


def register_kaspa_l1_apis(
    *,
    gateway_url: str,
    api_key: str,
    feed_secret: str,
    network: str,
    skip_existing: bool = False,
    dry_run: bool = False,
    http_fn: HttpFn = _default_http,
) -> list[dict[str, str]]:
    base = gateway_url.rstrip("/")
    selected_specs = specs_for_network(network)
    selected_slugs = {spec.slug for spec in selected_specs}

    results: list[dict[str, str]] = []
    for spec in KASPA_L1_API_SPECS:
        if spec.slug not in selected_slugs:
            results.append({"slug": spec.slug, "action": "skipped_network", "network": network})

    if dry_run:
        for spec in selected_specs:
            results.append(
                {
                    "slug": spec.slug,
                    "action": "dry_run",
                    "upstream_url": f"{base}{spec.internal_path}",
                }
            )
        return results

    list_status, existing_data = http_fn("GET", f"{base}/v1/endpoints", api_key, None)
    if list_status != 200 or not isinstance(existing_data, list):
        raise RuntimeError(f"Failed to list existing endpoints: HTTP {list_status} ({existing_data})")

    by_slug: dict[str, str] = {}
    for item in existing_data:
        if isinstance(item, dict) and isinstance(item.get("slug"), str) and isinstance(item.get("id"), str):
            by_slug[item["slug"]] = item["id"]

    for spec in selected_specs:
        if spec.slug in by_slug:
            if skip_existing:
                results.append({"slug": spec.slug, "action": "skipped", "id": by_slug[spec.slug]})
                continue
            update_payload = build_update_payload(spec, gateway_url=base, feed_secret=feed_secret)
            patch_status, patch_body = http_fn(
                "PATCH",
                f"{base}/v1/endpoints/{by_slug[spec.slug]}",
                api_key,
                update_payload,
            )
            if patch_status != 200:
                raise RuntimeError(f"Failed to update {spec.slug}: HTTP {patch_status} ({patch_body})")
            results.append({"slug": spec.slug, "action": "updated", "id": by_slug[spec.slug]})
        else:
            create_payload = build_create_payload(spec, gateway_url=base, feed_secret=feed_secret)
            post_status, post_body = http_fn(
                "POST",
                f"{base}/v1/endpoints",
                api_key,
                create_payload,
            )
            if post_status not in (200, 201):
                raise RuntimeError(f"Failed to create {spec.slug}: HTTP {post_status} ({post_body})")
            endpoint_id = str(post_body.get("id", "")) if isinstance(post_body, dict) else ""
            results.append({"slug": spec.slug, "action": "created", "id": endpoint_id})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register the Kaspa L1 and KCC20 directory endpoints.")
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("KASGATE_GATEWAY_URL", ""),
        help="Public base URL of the target KasGate gateway.",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("KASGATE_API_KEY", ""),
        help="Merchant API key with permission to create and update catalog endpoints.",
    )
    parser.add_argument(
        "--feed-secret",
        default=os.environ.get("FEED_SECRET", ""),
        help="Shared FEED_SECRET value configured on the gateway.",
    )
    parser.add_argument(
        "--network",
        default=os.environ.get("KASPA_NETWORK", TESTNET_10_NETWORK),
        choices=SUPPORTED_NETWORKS,
        help="Target Kaspa network (kaspa:testnet-10 registers all 5; kaspa:mainnet skips kcc20-decode).",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Leave already registered endpoints untouched instead of updating them.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without making HTTP calls.",
    )
    args = parser.parse_args(argv)
    if not args.gateway_url:
        parser.error("--gateway-url or KASGATE_GATEWAY_URL is required")
    if not args.dry_run and (not args.api_key or not args.feed_secret):
        parser.error("--api-key and --feed-secret (or env vars) are required unless --dry-run is set")

    summary = register_kaspa_l1_apis(
        gateway_url=args.gateway_url,
        api_key=args.api_key,
        feed_secret=args.feed_secret,
        network=args.network,
        skip_existing=args.skip_existing,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
