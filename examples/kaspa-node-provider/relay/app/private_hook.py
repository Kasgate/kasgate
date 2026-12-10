"""Private 402 hook: terminates kasgate-private-402-v1 in the relay, in front of the kaspad routes.

For a request with exactly one `X-KasGate-Encrypted: 1` header the hook opens the envelope with
the relay's X25519 key, hands the plaintext request to the relay routes (so kaspad sees plaintext),
buffers the whole response and returns it encrypted to the buyer, as the SDK's `private402Seller`
does (docs/CONTRACTS.md, Private 402):

* A method that is not an HTTP token: plaintext 400 `bad_request`. HEAD, OPTIONS, TRACE, CONNECT or
  a method that is not letters only: plaintext 400 `private_method_unsupported`.
* The AAD target comes only from the gateway's `X-KasGate-Request-Target`. Missing or unusable:
  plaintext 400 `private_request_target_missing`.
* An envelope that cannot be parsed, a bad `epk` or all-zero DH, or a kid that is not this
  relay's: plaintext 400 `private_envelope_invalid`. Unknown envelope fields, an AEAD failure, a
  bad `h` or a body on a GET: encrypted 400 `private_envelope_invalid`.
* A route 402 on an opened request: HTTP 200, encrypted, keeping the body and content-type, with
  `h["upstream-status"] = "402"`. A 1xx, 204, 205 or 304: HTTP 200 with an empty `b` and
  `upstream-status`.
* A route that raises, sends no response or sends too much: encrypted 500.
* Response headers other than content-type are dropped. The relay never redirects.
* Plaintext requests (no strict `X-KasGate-Encrypted: 1`) pass through untouched.

Nothing (body, envelope, plaintext, key) is logged: log lines carry an outcome or an exception
type only.
"""

import json
import logging
import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from app.private402 import (
    ENCRYPTED_CONTENT_TYPE,
    EnvelopeInvalid,
    InnerMessage,
    ReplyContext,
    SellerEnvelopeError,
    SellerKey,
    normalize_target,
    open_request,
    seal_response,
)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

ENCRYPTED_HEADER = b"x-kasgate-encrypted"
TARGET_HEADER = b"x-kasgate-request-target"
INDEX_HEADER = b"x-kasgate-private-index"
MAX_ENVELOPE_BYTES = 512 * 1024
"""Largest request envelope read; the plaintext routes keep their own limits (tx: 100 KiB)."""
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
"""Largest route response buffered for encryption: the SDK seller default (10 MiB).

The gateway's own upstream limit (MAX_RESPONSE_BODY_BYTES) is 32 MiB."""
UNSUPPORTED_METHODS = frozenset({"HEAD", "OPTIONS", "TRACE", "CONNECT"})
BODYLESS_METHODS = frozenset({"GET"})
NO_BODY_STATUSES = frozenset({204, 205, 304}) | frozenset(range(100, 200))
_DROPPED_INNER_HEADERS = frozenset(
    {
        ENCRYPTED_HEADER,
        TARGET_HEADER,
        INDEX_HEADER,
        b"content-type",
        b"content-length",
        b"transfer-encoding",
    }
)
_LETTERS_RE = re.compile(r"^[A-Za-z]+$")
#: RFC 9110 token, the shape of an HTTP method (20:03 ruling: anything else is 400 bad_request).
_HTTP_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

logger = logging.getLogger("kasrelay.private402")


def _error_body(code: str) -> bytes:
    return json.dumps({"error": code}, separators=(",", ":")).encode()


async def _send_plain(send: Send, status: int, code: str) -> None:
    body = _error_body(code)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _single_target(headers: list[tuple[bytes, bytes]]) -> str | None:
    values = [value for name, value in headers if name.lower() == TARGET_HEADER]
    if len(values) != 1:
        return None
    try:
        return normalize_target(values[0].decode("ascii"))
    except (UnicodeDecodeError, EnvelopeInvalid):
        return None


async def _read_body(receive: Receive, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            break
        chunk = bytes(message.get("body") or b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def is_encrypted(headers: list[tuple[bytes, bytes]]) -> bool:
    """Strict `X-KasGate-Encrypted: 1`: exactly one copy, value exactly `1`; else absent."""
    return [value for name, value in headers if name.lower() == ENCRYPTED_HEADER] == [b"1"]


class Private402Hook:
    """ASGI middleware. Without a key, encrypted requests get plaintext 400 private_not_enabled."""

    def __init__(
        self,
        app: ASGIApp,
        key: SellerKey | None,
        max_envelope_bytes: int = MAX_ENVELOPE_BYTES,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.app = app
        self.key = key
        self.max_envelope_bytes = max_envelope_bytes
        self.max_response_bytes = max_response_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = [(bytes(n), bytes(v)) for n, v in scope.get("headers") or []]
        if not is_encrypted(headers):
            await self.app(scope, receive, send)
            return
        started = False

        async def tracked(message: Message) -> None:
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self._handle(scope, headers, receive, tracked)
        except Exception as exc:  # never a traceback or plaintext detail; the type name only
            logger.error("private402: request handling failed (%s)", type(exc).__name__)
            if not started:
                await _send_plain(send, 500, "internal_error")

    async def _handle(
        self, scope: Scope, headers: list[tuple[bytes, bytes]], receive: Receive, send: Send
    ) -> None:
        key = self.key
        if key is None:
            await _send_plain(send, 400, "private_not_enabled")
            return
        raw_method = str(scope.get("method", ""))
        method = raw_method.upper()
        if _HTTP_TOKEN_RE.fullmatch(raw_method) is None:
            await _send_plain(send, 400, "bad_request")
            return
        if _LETTERS_RE.fullmatch(raw_method) is None or method in UNSUPPORTED_METHODS:
            await _send_plain(send, 400, "private_method_unsupported")
            return
        target = _single_target(headers)
        if target is None:
            await _send_plain(send, 400, "private_request_target_missing")
            return
        body = await _read_body(receive, self.max_envelope_bytes)
        if body is None:
            await _send_plain(send, 413, "body_too_large")
            return
        try:
            opened = open_request(key, method, target, body)
        except SellerEnvelopeError as exc:
            logger.info(
                "private402: rejected request envelope (%s reply)",
                "encrypted" if exc.reply is not None else "plaintext",
            )
            if exc.reply is None:
                await _send_plain(send, 400, "private_envelope_invalid")
            else:
                await self._send_error(send, key, exc.reply, 400, "private_envelope_invalid")
            return
        if method in BODYLESS_METHODS and opened.message.body:
            await self._send_error(send, key, opened.reply, 400, "private_envelope_invalid")
            return
        await self._serve(scope, headers, receive, send, key, opened.reply, opened.message)

    async def _serve(
        self,
        scope: Scope,
        headers: list[tuple[bytes, bytes]],
        receive: Receive,
        send: Send,
        key: SellerKey,
        reply: ReplyContext,
        request: InnerMessage,
    ) -> None:
        inner_headers = [(n, v) for n, v in headers if n.lower() not in _DROPPED_INNER_HEADERS]
        if request.content_type is not None:
            inner_headers.append((b"content-type", request.content_type.encode("latin-1")))
        inner_headers.append((b"content-length", str(len(request.body)).encode()))
        inner_scope: Scope = {**scope, "headers": inner_headers}
        # No pathsend or zero-copy: every response byte goes through the buffer.
        inner_scope.pop("extensions", None)
        delivered = False

        async def inner_receive() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": request.body, "more_body": False}
            return await receive()

        status = 0
        content_type: str | None = None
        chunks: list[bytes] = []
        size = 0
        overflow = False

        async def inner_send(message: Message) -> None:
            nonlocal status, content_type, size, overflow
            kind = message.get("type")
            if kind == "http.response.start":
                status = int(message["status"])
                for name, value in message.get("headers") or []:
                    if bytes(name).lower() == b"content-type" and content_type is None:
                        content_type = bytes(value).decode("latin-1")
            elif kind == "http.response.body":
                chunk = bytes(message.get("body") or b"")
                size += len(chunk)
                if size > self.max_response_bytes:
                    overflow = True
                elif not overflow:
                    chunks.append(chunk)

        try:
            await self.app(inner_scope, inner_receive, inner_send)
        except Exception as exc:
            logger.error("private402: relay route raised %s", type(exc).__name__)
            await self._send_error(send, key, reply, 500, "internal_error")
            return
        if not 100 <= status <= 599:
            logger.error("private402: relay route sent no valid status")
            await self._send_error(send, key, reply, 500, "internal_error")
            return
        if overflow:
            await self._send_error(send, key, reply, 500, "private_response_too_large")
            return
        if status in NO_BODY_STATUSES:
            message = InnerMessage(body=b"", upstream_status=status)
            status = 200
        elif status == 402:
            # A route 402 on an opened request is an application answer, not a payment challenge:
            # carry it inside an encrypted 200 so the buyer never reads it as a reason to pay again.
            message = InnerMessage(b"".join(chunks), content_type, upstream_status=402)
            status = 200
        else:
            message = InnerMessage(b"".join(chunks), content_type)
        await self._send_sealed(send, key, reply, status, message)

    async def _send_error(
        self, send: Send, key: SellerKey, reply: ReplyContext, status: int, code: str
    ) -> None:
        message = InnerMessage(_error_body(code), "application/json")
        await self._send_sealed(send, key, reply, status, message)

    async def _send_sealed(
        self, send: Send, key: SellerKey, reply: ReplyContext, status: int, message: InnerMessage
    ) -> None:
        envelope = seal_response(key, reply, status, message)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", ENCRYPTED_CONTENT_TYPE.encode()),
                    (ENCRYPTED_HEADER, b"1"),
                    (b"content-length", str(len(envelope)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": envelope, "more_body": False})
