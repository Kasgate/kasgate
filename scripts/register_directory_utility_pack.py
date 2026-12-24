#!/usr/bin/env python3
"""Idempotently register the five Directory Utility Pack endpoints on a KasGate gateway.

Usage:
    KASGATE_API_KEY=... FEED_SECRET=... python3 scripts/register_directory_utility_pack.py \
        --gateway-url https://api.kasgate.app

Pass --dry-run to print payloads without calling the gateway API.
Pass --skip-existing to leave already registered slugs untouched instead of updating them.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

FEED_AUTH_HEADER = "X-KasGate-Feed-Secret"
DEFAULT_PRICE_SOMPI = 60_000_000
DEFAULT_FREE_TRIAL_CALLS = 1


@dataclass(frozen=True)
class UtilityPackSpec:
    slug: str
    name: str
    category: str
    description: str
    agent_roles: tuple[str, ...]
    feed_path: str
    price_sompi: int = DEFAULT_PRICE_SOMPI


UTILITY_PACK_ENDPOINTS: tuple[UtilityPackSpec, ...] = (
    UtilityPackSpec(
        slug="url-screenshot",
        name="URL Screenshot & PDF Render",
        category="web-tools",
        description=(
            "Render a public web page to a PNG screenshot or PDF document using headless Chromium "
            "behind a local SSRF-enforcing proxy. Query params: url (required), format (png|pdf), "
            "width (320..1920), height (240..1920), full_page (true|false)."
        ),
        agent_roles=("scraping", "research", "media"),
        feed_path="/internal/feeds/url-screenshot",
    ),
    UtilityPackSpec(
        slug="pdf-to-markdown",
        name="PDF to Markdown & Table Extractor",
        category="web-tools",
        description=(
            "Fetch a public PDF document and extract clean Markdown, structured tables, and document "
            "metadata with strict size, page, and timeout guards. Query params: url (required), "
            "max_pages (1..50, default 25)."
        ),
        agent_roles=("research", "data", "scraping"),
        feed_path="/internal/feeds/pdf-to-markdown",
    ),
    UtilityPackSpec(
        slug="domain-security",
        name="Domain Security & TLS Audit",
        category="network-security",
        description=(
            "Audit a public domain with IP-pinned TLS certificate inspection, HTTPS security header "
            "checks, and SPF, DMARC, and optional DKIM DNS TXT verification. Query params: "
            "domain (required), dkim_selector (optional)."
        ),
        agent_roles=("research", "data"),
        feed_path="/internal/feeds/domain-security",
    ),
    UtilityPackSpec(
        slug="rss-to-json",
        name="RSS & Atom Feed Normalizer",
        category="web-tools",
        description=(
            "Fetch and normalize RSS 2.0, Atom 1.0, and RDF/RSS 1.0 feeds into clean structured JSON "
            "using XXE-safe XML parsing. Query params: url (required), limit (1..50, default 20)."
        ),
        agent_roles=("research", "data", "scraping"),
        feed_path="/internal/feeds/rss-to-json",
    ),
    UtilityPackSpec(
        slug="web-metadata",
        name="Structured Metadata & Sitemap Extractor",
        category="web-tools",
        description=(
            "Extract HTML title, description, canonical link, OpenGraph, Twitter cards, JSON-LD, "
            "robots.txt rules, and sitemap.xml URLs from a public web page. Query params: "
            "url (required), include_sitemap (true|false), max_sitemap_urls (1..200, default 50)."
        ),
        agent_roles=("research", "scraping", "data"),
        feed_path="/internal/feeds/web-metadata",
    ),
)


def build_create_payload(
    spec: UtilityPackSpec,
    *,
    gateway_url: str,
    feed_secret: str,
    free_trial_calls: int = DEFAULT_FREE_TRIAL_CALLS,
) -> dict[str, Any]:
    base = gateway_url.rstrip("/")
    return {
        "name": spec.name,
        "slug": spec.slug,
        "description": spec.description,
        "category": spec.category,
        "agent_roles": list(spec.agent_roles),
        "pricing_mode": "flat",
        "upstream_url": f"{base}{spec.feed_path}",
        "upstream_headers": {FEED_AUTH_HEADER: feed_secret},
        "price_currency": "KAS",
        "price_sompi": spec.price_sompi,
        "allowed_methods": ["GET"],
        "is_public_listed": True,
        "free_trial_calls": free_trial_calls,
    }


def build_update_payload(
    spec: UtilityPackSpec,
    *,
    gateway_url: str,
    feed_secret: str,
    free_trial_calls: int = DEFAULT_FREE_TRIAL_CALLS,
) -> dict[str, Any]:
    payload = build_create_payload(
        spec,
        gateway_url=gateway_url,
        feed_secret=feed_secret,
        free_trial_calls=free_trial_calls,
    )
    payload.pop("slug", None)
    payload.pop("pricing_mode", None)
    return payload


def _http_json(
    method: str,
    url: str,
    *,
    api_key: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "X-API-Key": api_key,
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if not url.startswith(("http://", "https://")):
        raise ValueError("gateway_url must use http:// or https://")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = raw
        return exc.code, body


def register_utility_pack(
    *,
    gateway_url: str,
    api_key: str,
    feed_secret: str,
    skip_existing: bool = False,
    dry_run: bool = False,
    http_fn: Any = _http_json,
) -> list[dict[str, str]]:
    base = gateway_url.rstrip("/")
    results: list[dict[str, str]] = []

    if dry_run:
        for spec in UTILITY_PACK_ENDPOINTS:
            results.append({"slug": spec.slug, "action": "dry_run", "category": spec.category})
        return results

    status, existing_body = http_fn("GET", f"{base}/v1/endpoints", api_key=api_key)
    if status != 200:
        raise RuntimeError(f"Failed to list existing endpoints: HTTP {status} ({existing_body})")
    existing_items = existing_body if isinstance(existing_body, list) else existing_body.get("items", [])
    by_slug: dict[str, str] = {
        str(item["slug"]): str(item["id"])
        for item in existing_items
        if isinstance(item, dict) and item.get("slug") and item.get("id")
    }

    for spec in UTILITY_PACK_ENDPOINTS:
        if spec.slug in by_slug:
            if skip_existing:
                results.append({"slug": spec.slug, "action": "skipped", "id": by_slug[spec.slug]})
                continue
            update_payload = build_update_payload(spec, gateway_url=base, feed_secret=feed_secret)
            patch_status, patch_body = http_fn(
                "PATCH",
                f"{base}/v1/endpoints/{by_slug[spec.slug]}",
                api_key=api_key,
                payload=update_payload,
            )
            if patch_status != 200:
                raise RuntimeError(f"Failed to update {spec.slug}: HTTP {patch_status} ({patch_body})")
            results.append({"slug": spec.slug, "action": "updated", "id": by_slug[spec.slug]})
        else:
            create_payload = build_create_payload(spec, gateway_url=base, feed_secret=feed_secret)
            post_status, post_body = http_fn(
                "POST",
                f"{base}/v1/endpoints",
                api_key=api_key,
                payload=create_payload,
            )
            if post_status not in (200, 201):
                raise RuntimeError(f"Failed to create {spec.slug}: HTTP {post_status} ({post_body})")
            endpoint_id = str(post_body.get("id", "")) if isinstance(post_body, dict) else ""
            results.append({"slug": spec.slug, "action": "created", "id": endpoint_id})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register the five Directory Utility Pack endpoints.")
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("KASGATE_GATEWAY_URL", ""),
        help="Public base URL of the target KasGate gateway (for example https://api.kasgate.app).",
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
        "--skip-existing",
        action="store_true",
        help="Skip slugs that already exist instead of updating them.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without making HTTP requests.",
    )
    args = parser.parse_args(argv)

    if not args.gateway_url:
        parser.error("--gateway-url or KASGATE_GATEWAY_URL is required")
    if not args.dry_run and (not args.api_key or not args.feed_secret):
        parser.error("--api-key (KASGATE_API_KEY) and --feed-secret (FEED_SECRET) are required")
    if args.feed_secret and len(args.feed_secret) < 32:
        parser.error("FEED_SECRET must be at least 32 characters")

    outcomes = register_utility_pack(
        gateway_url=args.gateway_url,
        api_key=args.api_key,
        feed_secret=args.feed_secret,
        skip_existing=args.skip_existing,
        dry_run=args.dry_run,
    )
    print(json.dumps({"results": outcomes}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
