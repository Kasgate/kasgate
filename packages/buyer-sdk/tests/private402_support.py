"""Test doubles for kasgate-private-402-v1: an upstream ASGI app, and a gateway wrapper that behaves per CONTRACTS.

`PrivateGatewayWrapper` wraps any of the existing fake gateways (on-chain, prepaid, trial): it publishes `private402`
in the catalog, directory and 402s, applies the shape-only envelope check without decrypting, adds
`X-KasGate-Request-Target`, forwards the envelope bytes unchanged to the seller (the real `Private402Seller` over ASGI),
returns the seller's bytes unchanged, and signs a kasgate-receipt-v1 over those bytes. All keys are generated per test.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.bip340 import public_key_from_secret, sign_schnorr
from kasgate_client.private_seller import Private402Seller, Receive, Scope, SellerKey, Send
from kasgate_client.protocol import decode_header_bytes
from kasgate_client.receipt import RECEIPT_TAG, jcs_dumps, tagged_hash

SLUG = "vault"
SETTLED_AT = "2026-12-10T12:00:00.000Z"


class Upstream:
    """Plain ASGI app behind the seller helper. Records what it saw (the plaintext side)."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "http"
        body = b""
        while True:
            message = await receive()
            body += bytes(message.get("body") or b"")
            if not message.get("more_body", False):
                break
        headers = {bytes(k).decode().lower(): bytes(v).decode() for k, v in scope["headers"]}
        path = scope["path"]
        self.seen.append({"method": scope["method"], "path": path, "headers": headers, "body": body})
        if path.endswith("/empty"):
            await _reply(send, 204, b"", None)
        elif path.endswith("/missing"):
            await _reply(send, 404, b'{"error":"not_found"}', "application/json")
        elif path.endswith("/handler402"):
            await _reply(
                send,
                402,
                b'{"error":"payment_expired","message":"handler body"}',
                "application/json",
                extra=[(b"x-internal", b"leak-me")],
            )
        elif path.endswith("/boom"):
            raise RuntimeError("upstream exploded")
        else:
            payload = {
                "method": scope["method"],
                "query": scope["query_string"].decode(),
                "content_type": headers.get("content-type"),
                "body": body.decode("utf-8", "replace"),
            }
            await _reply(
                send, 200, json.dumps(payload).encode(), "application/json", extra=[(b"x-seller-secret", b"dropped")]
            )


async def _reply(
    send: Send, status: int, body: bytes, content_type: str | None, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    headers = list(extra or [])
    if content_type is not None:
        headers.append((b"content-type", content_type.encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def gateway_shape_ok(body: bytes, kid: str) -> bool:
    """The gateway's shape-only check (CONTRACTS), written independently of the SDK. Unknown fields are ignored."""
    try:
        obj = json.loads(body)
        if not isinstance(obj, dict) or obj.get("v") != 1 or isinstance(obj.get("v"), bool) or obj.get("kid") != kid:
            return False
        sizes = {}
        for name in ("epk", "n", "ct"):
            text = obj[name]
            if not isinstance(text, str) or "=" in text:
                return False
            sizes[name] = len(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    except (ValueError, KeyError, TypeError):
        return False
    return sizes["epk"] == 32 and sizes["n"] == 12 and sizes["ct"] >= 16


def normalized_target(request: httpx.Request) -> str:
    raw = request.url.raw_path.decode()
    return raw[:-1] if raw.endswith("?") and raw.count("?") == 1 else raw


class PrivateGatewayWrapper:
    def __init__(self, inner: Callable[[httpx.Request], httpx.Response], key: SellerKey | None = None) -> None:
        self.inner = inner
        self.key = key or SellerKey(_generate())
        self.upstream = Upstream()
        self.seller = Private402Seller(self.upstream, key=self.key)
        self._seller_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.seller), base_url="http://seller.test"
        )
        self.enabled = True
        self.catalog_copy: dict[str, Any] | None = self.published()
        self.directory_copy: dict[str, Any] | None = self.published()
        self.challenge_copy: dict[str, Any] | None = self.published()
        self.body_copy: dict[str, Any] | None = self.published()
        self.add_target = True
        self.receipt_secret = os.urandom(32)
        self.receipt_pubkey = public_key_from_secret(self.receipt_secret).hex()
        self.p_requests: list[httpx.Request] = []
        self.forwarded: list[bytes] = []
        self.last_response_body: bytes | None = None
        self.response_hook: (
            Callable[[httpx.Request, httpx.Response], httpx.Response | Awaitable[httpx.Response]] | None
        ) = None
        self.min_output_sompi = 20_000_000

    def published(self) -> dict[str, Any]:
        return {"v": 1, "pubkey": self.key.pubkey, "kid": self.key.kid}

    async def aclose(self) -> None:
        await self._seller_http.aclose()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/catalog/{SLUG}":
            item: dict[str, Any] = {"slug": SLUG, "name": "Vault"}
            if self.catalog_copy is not None:
                item["private402"] = self.catalog_copy
            return httpx.Response(200, json=item)
        if path == "/v1/directory":
            entry: dict[str, Any] = {"slug": SLUG}
            if self.directory_copy is not None:
                entry["private402"] = self.directory_copy
            return httpx.Response(
                200,
                json={"network": "kaspa:testnet-10", "min_output_sompi": self.min_output_sompi, "endpoints": [entry]},
            )
        if not path.startswith("/p/"):
            return self.inner(request)
        self.p_requests.append(request)
        encrypted = request.headers.get_list("x-kasgate-encrypted") == ["1"]
        if encrypted:
            if not self.enabled:
                return _error(400, "private_not_enabled")
            if request.method in ("HEAD", "OPTIONS"):
                return _error(400, "private_method_unsupported")
            if not gateway_shape_ok(request.content, self.key.kid):
                return _error(400, "private_envelope_invalid")
        response = self.inner(request)
        if response.status_code == 402:
            return self._with_copies(response)
        if not encrypted or response.status_code >= 400:
            return response
        forwarded = await self._forward(request)
        if self.response_hook is not None:
            hooked = self.response_hook(request, forwarded)
            forwarded = await hooked if isinstance(hooked, Awaitable) else hooked
        return self._settled(request, response, forwarded)

    async def _forward(self, request: httpx.Request) -> httpx.Response:
        headers = {"content-type": request.headers["content-type"], "x-kasgate-encrypted": "1"}
        if self.add_target:
            headers["X-KasGate-Request-Target"] = normalized_target(request)
        self.forwarded.append(request.content)
        return await self._seller_http.request(
            request.method, request.url.raw_path.decode(), content=request.content, headers=headers
        )

    def _settled(self, request: httpx.Request, paid: httpx.Response, upstream: httpx.Response) -> httpx.Response:
        body = upstream.content
        self.last_response_body = body
        headers = [(k, v) for k, v in paid.headers.multi_items() if k.lower() not in ("content-type", "content-length")]
        for name in ("content-type", "x-kasgate-encrypted"):
            for value in upstream.headers.get_list(name):
                headers.append((name, value))
        digest = hashlib.sha256(body).hexdigest()
        headers.append(("X-KasGate-Response-Hash", digest))
        headers.append(("X-KasGate-Receipt", self.receipt_header(request, paid, body, upstream.status_code)))
        return httpx.Response(upstream.status_code, headers=headers, content=body)

    def receipt_fields(self, request: httpx.Request, paid: httpx.Response, body: bytes, status: int) -> dict[str, Any]:
        txid = settled_txid(paid)
        request_sha = hashlib.sha256(
            f"{request.method}\n{normalized_target(request)}\n{hashlib.sha256(request.content).hexdigest()}".encode()
        ).hexdigest()
        return {
            "endpoint_slug": SLUG,
            "key_id": self.receipt_pubkey,
            "request_sha256": request_sha,
            "response_sha256": hashlib.sha256(body).hexdigest(),
            "response_status": status,
            "scheme": "kasgate-receipt-v1",
            "settled_at": SETTLED_AT,
            "txid": txid,
        }

    def receipt_header(self, request: httpx.Request, paid: httpx.Response, body: bytes, status: int) -> str:
        fields = self.receipt_fields(request, paid, body, status)
        signature = sign_schnorr(tagged_hash(RECEIPT_TAG, jcs_dumps(fields)), self.receipt_secret, os.urandom(32))
        signed = {**fields, "gateway_signature": signature.hex()}
        return base64.b64encode(json.dumps(signed).encode()).decode()

    def _with_copies(self, response: httpx.Response) -> httpx.Response:
        headers = [
            (k, v) for k, v in response.headers.multi_items() if k.lower() not in ("content-length", "payment-required")
        ]
        raw = response.headers.get("PAYMENT-REQUIRED")
        if raw is not None:
            terms = json.loads(decode_header_bytes(raw))
            envelope: dict[str, Any] = {"x402Version": 2, "accepts": [terms]}
            if self.challenge_copy is not None:
                envelope["extensions"] = {"kasgate": {"private402": self.challenge_copy}}
            headers.append(("PAYMENT-REQUIRED", base64.b64encode(json.dumps(envelope).encode()).decode()))
        try:
            body = json.loads(response.content)
        except ValueError:
            body = {}
        if self.body_copy is not None:
            body["extensions"] = {"kasgate": {"private402": self.body_copy}}
        return httpx.Response(402, headers=headers, json=body)


def settled_txid(paid: httpx.Response) -> str:
    """The txid the gateway's receipt carries: the on-chain txId, or prepaid:<debitId>."""
    payment = paid.headers.get("PAYMENT-RESPONSE")
    if payment is not None:
        return str(json.loads(decode_header_bytes(payment))["txId"])
    prepaid = paid.headers.get("X-KasGate-Prepaid-Receipt")
    if prepaid is not None:
        return "prepaid:" + str(json.loads(decode_header_bytes(prepaid))["debitId"])
    return "ab" * 32


def _error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": code, "message": code, "accepts": None})


def _generate() -> Any:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    return X25519PrivateKey.generate()
