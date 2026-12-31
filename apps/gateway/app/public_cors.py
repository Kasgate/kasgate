"""Path aware public CORS for the gateway's discovery and HTTP 402 routes.

The gateway's CORSMiddleware stays origin locked (settings.cors_origins) for every route. This outermost middleware
adds `Access-Control-Allow-Origin: *` (never with credentials) ONLY on the public discovery and paid proxy routes
listed below, and answers their CORS preflight with 200. Authenticated merchant and admin routes (/api/*,
/v1/merchants/me*, /v1/endpoints*, /v1/pay/* other than the exact /v1/pay/config, ...) are never matched.
"""

from __future__ import annotations

import re
from typing import Final

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC_ALLOW_HEADERS: Final = (
    "PAYMENT-SIGNATURE, X-PAYMENT, X-KasGate-Prepaid, X-KasGate-Agent-Key, X-KasGate-Trial, X-KasGate-Max-Price, "
    "X-KasGate-Expected-Price-Sompi, X-KasGate-Max-Drift-Bps, X-KasGate-Max-Price-Sompi, Idempotency-Key, "
    "X-Payment-Secret, Authorization, Content-Type"
)
PUBLIC_EXPOSE_HEADERS: Final = (
    "PAYMENT-REQUIRED, PAYMENT-RESPONSE, WWW-Authenticate, X-KasGate-Receipt, X-KasGate-Response-Hash, "
    "X-KasGate-Prepaid-Receipt, X-KasGate-Trial-Offer, X-KasGate-Trial-Receipt"
)
PROXY_METHODS: Final = "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS"
PLAYGROUND_METHODS: Final = "POST, OPTIONS"
READ_METHODS: Final = "GET, HEAD, OPTIONS"
PREFLIGHT_MAX_AGE: Final = "600"

# Exact public paths mapped to the methods a preflight may use.
_EXACT_PUBLIC_PATHS: Final[dict[str, str]] = {
    "/v1/directory": READ_METHODS,
    "/v1/catalog": READ_METHODS,
    "/v1/merchants": READ_METHODS,
    "/llms.txt": READ_METHODS,
    "/v1/openapi.json": READ_METHODS,
    "/v1/openapi.yaml": READ_METHODS,
    "/v1/pay/config": READ_METHODS,
    "/health": READ_METHODS,
    "/healthz": READ_METHODS,
    "/robots.txt": READ_METHODS,
}
_PLAYGROUND_RE: Final = re.compile(r"/v1/directory/[^/]+/playground-trial")
_CATALOG_ITEM_RE: Final = re.compile(r"/v1/catalog/[^/]+")
_WELL_KNOWN_PREFIX: Final = "/.well-known/"
_PROXY_PREFIX: Final = "/p/"
_INVOICE_SWAPS_PREFIX: Final = "/v1/invoice-swaps/"
# A path that is not already normalized never matches: no empty, "." or ".." segments, no backslash, no NUL.
_UNSAFE_SEGMENT: Final = frozenset({"", ".", ".."})


def _is_normalized(path: str) -> bool:
    if not path.startswith("/") or "\\" in path or "\x00" in path or "%" in path:
        return False
    segments = path.split("/")[1:]
    if path.endswith("/") and len(segments) > 1:
        return False
    return not any(segment in _UNSAFE_SEGMENT for segment in segments)


def public_cors_methods(path: str) -> str | None:
    """Allowed preflight methods when `path` is a public discovery or 402 route, otherwise None."""
    if not _is_normalized(path):
        return None
    exact = _EXACT_PUBLIC_PATHS.get(path)
    if exact is not None:
        return exact
    if path.startswith(_PROXY_PREFIX) and len(path) > len(_PROXY_PREFIX):
        return PROXY_METHODS
    if path.startswith(_WELL_KNOWN_PREFIX) and len(path) > len(_WELL_KNOWN_PREFIX):
        return READ_METHODS
    if _PLAYGROUND_RE.fullmatch(path):
        return PLAYGROUND_METHODS
    if _CATALOG_ITEM_RE.fullmatch(path):
        return READ_METHODS
    if path.startswith(_INVOICE_SWAPS_PREFIX) and len(path) > len(_INVOICE_SWAPS_PREFIX):
        return "GET, POST, OPTIONS"
    return None


def _is_preflight(scope: Scope) -> bool:
    if scope.get("method") != "OPTIONS":
        return False
    names = {name.lower() for name, _ in scope.get("headers", [])}
    return b"origin" in names and b"access-control-request-method" in names


class PublicDiscoveryCorsMiddleware:
    """Outermost: wildcard CORS on the public discovery and HTTP 402 routes only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        methods = public_cors_methods(str(scope.get("path", "")))
        if methods is None:
            await self.app(scope, receive, send)
            return
        if _is_preflight(scope):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"access-control-allow-origin", b"*"),
                        (b"access-control-allow-methods", methods.encode("latin-1")),
                        (b"access-control-allow-headers", PUBLIC_ALLOW_HEADERS.encode("latin-1")),
                        (b"access-control-expose-headers", PUBLIC_EXPOSE_HEADERS.encode("latin-1")),
                        (b"access-control-max-age", PREFLIGHT_MAX_AGE.encode("latin-1")),
                        (b"content-length", b"0"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_public(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Access-Control-Allow-Origin"] = "*"
                # Keep headers the route already exposed (for example PAYMENT-SIGNATURE) and add the public set.
                exposed = [h.strip() for h in headers.get("Access-Control-Expose-Headers", "").split(",") if h.strip()]
                seen = {h.lower() for h in exposed}
                for name in PUBLIC_EXPOSE_HEADERS.split(", "):
                    if name.lower() not in seen:
                        exposed.append(name)
                        seen.add(name.lower())
                headers["Access-Control-Expose-Headers"] = ", ".join(exposed)
                if "access-control-allow-credentials" in headers:
                    del headers["access-control-allow-credentials"]
            await send(message)

        await self.app(scope, receive, send_public)
