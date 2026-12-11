"""KasGate Private 402 demo seller (testnet-10 only): a tiny echo API behind the Private402Seller helper.

Run (inside the gateway image, see compose.yml):
    uvicorn seller_app:create_app --factory --host 0.0.0.0 --port 8402 --no-access-log

Routes (what the gateway reaches as <upstream_url>/echo and <upstream_url>/healthz):
    ANY  /echo     JSON: method, path, query, content type and the echoed body (capped at 64 KiB).
    GET  /healthz  JSON: status plus the PUBLIC private402 key and kid (never the private key).

Private402Seller handles requests that carry exactly one "X-KasGate-Encrypted: 1": it decrypts them, calls the inner
app with the plaintext request, then encrypts the response. Every other request (no header, other value, duplicate
header) passes through untouched, so /healthz and non-private paid calls behave like a normal API.

Nothing here logs a request body, envelope or key. The key file is read once from SELLER_KEY_PATH (mode 0600).
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from kasgate_client.private_seller import Private402Seller, SellerKey

SERVICE = "kasgate-demo-seller"
MAX_ECHO_BODY_BYTES = 64 * 1024
ECHOED_HEADERS = ("content-type", "x-kasgate-private-index", "x-kasgate-request-target")
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def build_inner_app(key: SellerKey) -> FastAPI:
    inner = FastAPI(title=SERVICE, docs_url=None, redoc_url=None, openapi_url=None)

    @inner.get("/healthz")
    async def healthz() -> dict[str, Any]:
        # pubkey and kid are public values: they are what the endpoint registers as private_pubkey.
        return {"status": "ok", "service": SERVICE, "private402": {"v": 1, "pubkey": key.pubkey, "kid": key.kid}}

    @inner.api_route("/echo", methods=ALL_METHODS)
    async def echo(request: Request) -> JSONResponse:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_ECHO_BODY_BYTES:
            return _too_large()
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_ECHO_BODY_BYTES:
                return _too_large()
            chunks.append(chunk)
        body = b"".join(chunks)
        text: str | None
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        parsed: Any = None
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        query = request.scope.get("query_string", b"").decode("latin-1")
        payload: dict[str, Any] = {
            "ok": True,
            "service": SERVICE,
            "method": request.method,
            "path": request.url.path,
            "query": query,
            "query_params": parse_qs(query, keep_blank_values=True),
            "headers": {name: request.headers[name] for name in ECHOED_HEADERS if name in request.headers},
            "body_bytes": len(body),
            "body": text,
            "body_base64": base64.b64encode(body).decode("ascii") if body and text is None else None,
            "json": parsed,
            "served_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return JSONResponse(payload)

    return inner


def _too_large() -> JSONResponse:
    return JSONResponse(
        {"error": "request_too_large", "message": "the demo echo accepts up to 64 KiB"}, status_code=413
    )


def create_app(key_path: str | os.PathLike[str] | None = None) -> Private402Seller:
    """The ASGI app to serve. `key_path` defaults to the SELLER_KEY_PATH environment variable (required)."""
    path = key_path or os.environ.get("SELLER_KEY_PATH")
    if not path:
        raise SystemExit("SELLER_KEY_PATH is not set")
    key = SellerKey.from_file(path)
    return Private402Seller(
        build_inner_app(key),
        key=key,
        max_body_bytes=256 * 1024,  # envelope bytes (the 64 KiB echo cap applies to the decrypted body)
        max_response_bytes=1024 * 1024,
    )
