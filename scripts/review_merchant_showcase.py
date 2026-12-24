"""Review "Merchants Accepting KasGate" showcase submissions through the gateway admin API.

Usage:
    KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --list [--status pending]
    KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --approve my-shop
    KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --reject my-shop --reason "Broken site"

The base URL defaults to https://api.kasgate.app and can be set with --base-url or KASGATE_GATEWAY_URL.
Approving an already approved profile, or rejecting an already rejected profile with the same reason, is a no-op.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.parse
from typing import Any

DEFAULT_BASE_URL = "https://api.kasgate.app"
ADMIN_PATH = "/api/admin/merchants/showcase"
STATUSES = ("pending", "approved", "rejected", "all")
TIMEOUT_SECONDS = 30


class CliError(Exception):
    """A user facing failure."""


def _request(
    base_url: str,
    api_key: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> Any:
    url = base_url.rstrip("/") + path
    local = url.lower().startswith(("http://localhost", "http://127.0.0.1"))
    if not url.lower().startswith("https://") and not local:
        raise CliError("base URL must use https://")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    parts = urllib.parse.urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    connection_cls = (
        http.client.HTTPSConnection
        if parts.scheme == "https"
        else http.client.HTTPConnection
    )
    connection = connection_cls(
        parts.hostname or "", parts.port, timeout=TIMEOUT_SECONDS
    )
    try:
        connection.request(method, target, body=data, headers=headers)
        response = connection.getresponse()
        payload = response.read()
        if response.status >= 400:
            detail = payload.decode("utf-8", "replace")
            raise CliError(
                f"{method} {path} failed with HTTP {response.status}: {detail}"
            )
    except (OSError, http.client.HTTPException) as exc:
        raise CliError(f"{method} {path} failed: {exc}") from None
    finally:
        connection.close()
    return json.loads(payload) if payload else None


def list_profiles(
    base_url: str, api_key: str, status_filter: str
) -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    offset = 0
    while True:
        query = urllib.parse.urlencode(
            {"status": status_filter, "limit": 200, "offset": offset}
        )
        page = _request(base_url, api_key, "GET", f"{ADMIN_PATH}?{query}")
        batch = list(page.get("profiles", []))
        profiles.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(page.get("total", 0)):
            return profiles


def find_profile(base_url: str, api_key: str, slug: str) -> dict[str, Any]:
    for profile in list_profiles(base_url, api_key, "all"):
        if profile.get("slug") == slug:
            return profile
    raise CliError(f"no showcase profile with slug {slug!r}")


def review(
    base_url: str, api_key: str, slug: str, decision: str, reason: str | None
) -> dict[str, Any]:
    profile = find_profile(base_url, api_key, slug)
    if decision == "approve" and profile.get("status") == "approved":
        return {"unchanged": True, "profile": profile}
    if (
        decision == "reject"
        and profile.get("status") == "rejected"
        and profile.get("rejection_reason") == reason
    ):
        return {"unchanged": True, "profile": profile}
    body: dict[str, Any] = {"decision": decision}
    if reason is not None:
        body["reason"] = reason
    result: dict[str, Any] = _request(
        base_url, api_key, "POST", f"{ADMIN_PATH}/{profile['id']}/review", body
    )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review merchant showcase submissions."
    )
    parser.add_argument(
        "--base-url", default=os.environ.get("KASGATE_GATEWAY_URL", DEFAULT_BASE_URL)
    )
    parser.add_argument("--api-key", default=os.environ.get("KASGATE_ADMIN_API_KEY"))
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true", help="list submissions")
    action.add_argument(
        "--approve", metavar="SLUG", help="approve the profile with this slug"
    )
    action.add_argument(
        "--reject", metavar="SLUG", help="reject the profile with this slug"
    )
    parser.add_argument(
        "--status", choices=STATUSES, default="pending", help="status filter for --list"
    )
    parser.add_argument("--reason", help="rejection reason (required with --reject)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not args.api_key:
            raise CliError(
                "admin API key missing: set KASGATE_ADMIN_API_KEY or pass --api-key"
            )
        if args.list:
            profiles = list_profiles(args.base_url, args.api_key, args.status)
            print(
                json.dumps(
                    {
                        "status": args.status,
                        "total": len(profiles),
                        "profiles": profiles,
                    },
                    indent=2,
                )
            )
        elif args.approve:
            print(
                json.dumps(
                    review(args.base_url, args.api_key, args.approve, "approve", None),
                    indent=2,
                )
            )
        else:
            reason = " ".join((args.reason or "").split())
            if not reason:
                raise CliError("--reject requires a non-empty --reason")
            print(
                json.dumps(
                    review(args.base_url, args.api_key, args.reject, "reject", reason),
                    indent=2,
                )
            )
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
