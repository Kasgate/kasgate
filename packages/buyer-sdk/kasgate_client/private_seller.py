"""private402Seller: a reference ASGI middleware that terminates kasgate-private-402-v1 on the seller.

It decrypts each encrypted request with the seller's X25519 private key (read from a local file), hands the
plaintext request to the wrapped app, buffers the app's whole response and encrypts it back to the buyer:

* Only `X-KasGate-Encrypted: 1` (exactly one copy, exactly `1`) is encrypted; any other value is plaintext.
* The AAD target is taken only from `X-KasGate-Request-Target` (added by the gateway). Missing: plaintext 400
  `private_request_target_missing`, since the response AAD cannot be built without it.
* Unknown envelope fields, a kid that is not this seller's, an AEAD failure or a bad `h`: encrypted 400
  `private_envelope_invalid`. An envelope too broken to answer (bad JSON, bad `epk`, all-zero DH) gets that
  error as plaintext JSON; the buyer SDK's fail-closed rule turns either into `PrivateResponseInvalid`.
* Upstream 204, 205, 304 or a bodiless 1xx: HTTP 200 with an envelope whose `b` is empty and `h` carries `upstream-status`.
* A handler 402 on an opened request is an application response: HTTP 200 with an encrypted envelope that keeps the
  handler body and content-type and carries `h["upstream-status"] = "402"`. It is never relayed in plaintext, so it
  cannot be mistaken for a gateway payment challenge (gateway 402s happen before the request is opened).
* Response headers other than content-type are dropped. Nothing (body, envelope, plaintext, key) is ever logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from .exceptions import ConfigurationError, PrivateEnvelopeInvalid
from .private402 import (
    ENCRYPTED_CONTENT_TYPE,
    InnerMessage,
    Private402Info,
    ReplyContext,
    SellerEnvelopeError,
    open_request,
    public_bytes,
    seal_response,
    validate_method,
    validate_target,
)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024
"""CONTRACTS `MAX_REQUEST_BODY_BYTES` (10 MiB): the gateway's cap on envelope bytes."""
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024

_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
#: RFC 9110 token, the shape of an HTTP method.
_HTTP_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
SELLER_UNSUPPORTED_METHODS = frozenset({"HEAD", "OPTIONS", "TRACE", "CONNECT"})
"""Methods the seller refuses on an encrypted request with a plaintext 400 private_method_unsupported (JS matches).
The buyer client keeps its own, smaller UNSUPPORTED_METHODS (HEAD, OPTIONS) and is unchanged."""
_ENCRYPTED = b"x-kasgate-encrypted"
_TARGET = b"x-kasgate-request-target"
_NO_BODY_STATUSES = frozenset({204, 205, 304}) | frozenset(range(100, 200))
"""Upstream statuses that carry no body: answered as HTTP 200 with an empty b and h["upstream-status"]."""
_DROPPED_INNER_HEADERS = frozenset({_ENCRYPTED, b"content-type", b"content-length", b"transfer-encoding"})

logger = logging.getLogger(__name__)


class SellerKey:
    """The seller's X25519 private key. `repr` shows only the public kid; the secret is never exposed by this class."""

    __slots__ = ("_key", "info")

    def __init__(self, key: X25519PrivateKey) -> None:
        self._key = key
        self.info = Private402Info.from_pubkey(public_bytes(key))

    def __repr__(self) -> str:
        return f"SellerKey(kid={self.info.kid!r})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("SellerKey cannot be pickled")

    @property
    def private_key(self) -> X25519PrivateKey:
        return self._key

    @property
    def pubkey(self) -> str:
        """64 lowercase hex: the `private_pubkey` to publish on the endpoint."""
        return self.info.pubkey

    @property
    def kid(self) -> str:
        return self.info.kid

    @classmethod
    def from_file(cls, path: str | os.PathLike[str], *, allow_group_readable: bool = False) -> SellerKey:
        """Load a key file: 64 hex chars (optionally with a trailing newline), 32 raw bytes, or a PKCS#8 PEM.

        On POSIX the file must not be readable by group or others (like an SSH key) unless
        `allow_group_readable` is set. Error messages never include the file's contents.
        """
        file = Path(path)
        try:
            info = file.stat()
        except OSError as exc:
            raise ConfigurationError(f"Private 402 seller key file {file} cannot be read") from exc
        if os.name == "posix" and not allow_group_readable and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigurationError(
                f"Private 402 seller key file {file} is accessible by group or others; chmod 600 it"
            )
        try:
            raw = file.read_bytes()
        except OSError as exc:
            raise ConfigurationError(f"Private 402 seller key file {file} cannot be read") from exc
        return cls(_parse_key_bytes(raw, file))

    @classmethod
    def generate_file(cls, path: str | os.PathLike[str]) -> SellerKey:
        """Create a new key and write it as hex to a NEW file with mode 0600 (refuses to overwrite)."""
        key = X25519PrivateKey.generate()
        file = Path(path)
        try:
            fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise ConfigurationError(f"{file} already exists; refusing to overwrite a key file") from exc
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(key.private_bytes_raw().hex() + "\n")
        return cls(key)


def _parse_key_bytes(raw: bytes, file: Path) -> X25519PrivateKey:
    if len(raw) == 32:
        if all(byte in _HEX_DIGITS for byte in raw):
            raise ConfigurationError(
                f"{file} holds 32 ASCII hex digits: that is a truncated hex key (a hex key file needs 64 hex digits)"
            )
        return X25519PrivateKey.from_private_bytes(raw)
    text = raw.strip()
    if text.startswith(b"-----BEGIN"):
        try:
            loaded = load_pem_private_key(text, password=None)
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(f"{file} is not a readable PEM private key") from exc
        if not isinstance(loaded, X25519PrivateKey):
            raise ConfigurationError(f"{file} does not hold an X25519 private key")
        return loaded
    try:
        decoded = text.decode("ascii")
    except UnicodeDecodeError:
        decoded = ""
    if _HEX_KEY_RE.fullmatch(decoded) is None:
        raise ConfigurationError(f"{file} must hold 64 hex chars, 32 raw bytes or a PKCS#8 PEM X25519 key")
    return X25519PrivateKey.from_private_bytes(bytes.fromhex(decoded))


def _error_body(code: str, message: str) -> bytes:
    return json.dumps({"error": code, "message": message}, separators=(",", ":")).encode("utf-8")


class Private402Seller:
    """ASGI middleware (`private402Seller`): wrap the seller's app, e.g. `app = Private402Seller(app, key_path=...)`.

    Plaintext requests (no strict `X-KasGate-Encrypted: 1`) pass through untouched. Responses to encrypted
    requests are always buffered and encrypted; `max_response_bytes` bounds the buffer (an oversize response becomes
    an encrypted 500 `private_response_too_large`).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        key_path: str | os.PathLike[str] | None = None,
        key: SellerKey | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        if (key is None) == (key_path is None):
            raise ConfigurationError("pass exactly one of key_path or key")
        if max_body_bytes < 1 or max_response_bytes < 1:
            raise ConfigurationError("max_body_bytes and max_response_bytes must be positive")
        self.app = app
        self.key = key if key is not None else SellerKey.from_file(key_path)  # type: ignore[arg-type]
        self.max_body_bytes = max_body_bytes
        self.max_response_bytes = max_response_bytes

    @property
    def info(self) -> Private402Info:
        """The `private402 = {v, pubkey, kid}` object to publish."""
        return self.key.info

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one request. Nothing raised while handling an encrypted request escapes this boundary."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
        encrypted = [value for name, value in headers if name.lower() == _ENCRYPTED]
        if encrypted != [b"1"]:
            await self.app(scope, receive, send)  # strict "== 1": anything else is a plaintext request
            return
        sent_start = False

        async def tracked_send(message: Message) -> None:
            nonlocal sent_start
            if message.get("type") == "http.response.start":
                sent_start = True
            await send(message)

        try:
            await self._handle(scope, headers, receive, tracked_send)
        except Exception as exc:  # never leak a traceback; log the type only (no body, envelope or key)
            logger.error("private402: request handling failed (%s)", type(exc).__name__)
            if not sent_start:
                await _send_plain(send, 500, "internal_error", "the seller failed to answer")

    async def _handle(self, scope: Scope, headers: list[tuple[bytes, bytes]], receive: Receive, send: Send) -> None:
        raw_method = str(scope.get("method", ""))
        if _HTTP_TOKEN_RE.fullmatch(raw_method) is None:
            await _send_plain(send, 400, "bad_request", "the request method is not an HTTP token")
            return
        method = raw_method.upper()
        try:
            validate_method(method)
        except PrivateEnvelopeInvalid:
            await _send_plain(send, 400, "private_method_unsupported", "the request method cannot be encrypted")
            return
        if method in SELLER_UNSUPPORTED_METHODS:
            await _send_plain(send, 400, "private_method_unsupported", "HEAD, OPTIONS, TRACE and CONNECT cannot be encrypted")
            return
        targets = [value for name, value in headers if name.lower() == _TARGET]
        target = _decode_target(targets)
        if target is not None:
            try:
                validate_target(target)
            except PrivateEnvelopeInvalid:
                target = None  # CR or LF (or no leading slash): unusable, treated like a missing header
        if target is None:
            await _send_plain(
                send, 400, "private_request_target_missing", "X-KasGate-Request-Target is missing or invalid"
            )
            return
        body = await _read_body(receive, self.max_body_bytes)
        if body is None:
            await _send_plain(send, 413, "request_too_large", "request envelope is too large")
            return
        try:
            opened = open_request(self.key.private_key, method, target, body)
        except SellerEnvelopeError as exc:
            logger.info("private402: rejected request envelope (%s)", "encrypted reply" if exc.reply else "plaintext")
            if exc.reply is None:
                await _send_plain(send, 400, "private_envelope_invalid", "the request envelope is invalid")
            else:
                await self._send_error(
                    send, exc.reply, 400, "private_envelope_invalid", "the request envelope is invalid"
                )
            return

        inner_headers = [(name, value) for name, value in headers if name.lower() not in _DROPPED_INNER_HEADERS]
        if opened.message.content_type is not None:
            inner_headers.append((b"content-type", opened.message.content_type.encode("latin-1")))
        inner_headers.append((b"content-length", str(len(opened.message.body)).encode("ascii")))
        inner_scope: Scope = {**scope, "headers": inner_headers}
        inner_scope.pop("extensions", None)  # no zero-copy/pathsend: every response must pass through the buffer

        delivered = False

        async def inner_receive() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": opened.message.body, "more_body": False}
            return await receive()

        status = 500
        content_type: str | None = None
        raw_headers: list[tuple[bytes, bytes]] = []
        chunks: list[bytes] = []
        size = 0
        started = False
        overflow = False

        async def inner_send(message: Message) -> None:
            nonlocal status, content_type, size, started, overflow, raw_headers
            kind = message.get("type")
            if kind == "http.response.start":
                started = True
                status = int(message["status"])
                raw_headers = [(bytes(name), bytes(value)) for name, value in message.get("headers") or []]
                for name, value in raw_headers:
                    if name.lower() == b"content-type" and content_type is None:
                        content_type = value.decode("latin-1")
            elif kind == "http.response.body":
                chunk = bytes(message.get("body") or b"")
                size += len(chunk)
                if size > self.max_response_bytes:
                    overflow = True
                elif not overflow:
                    chunks.append(chunk)

        try:
            await self.app(inner_scope, inner_receive, inner_send)
        except Exception as exc:  # the app failed: answer with an encrypted 500, never leak a plaintext traceback
            logger.error("private402: wrapped app raised %s", type(exc).__name__)
            await self._send_error(send, opened.reply, 500, "internal_error", "the seller failed to answer")
            return
        if not started:
            await self._send_error(send, opened.reply, 500, "internal_error", "the seller sent no response")
            return
        if overflow:
            await self._send_error(
                send, opened.reply, 500, "private_response_too_large", "the seller response is too large"
            )
            return
        if not 100 <= status <= 599:
            logger.error("private402: wrapped app sent an invalid status")
            await self._send_error(send, opened.reply, 500, "internal_error", "the seller sent an invalid status")
            return
        if status in _NO_BODY_STATUSES:
            message = InnerMessage(body=b"", content_type=None, upstream_status=status)
            status = 200
        elif status == 402:
            # A handler 402 on an opened request is an application response, not a payment challenge (the gateway
            # already took the payment): HTTP 200, encrypted, with the handler body and h["upstream-status"] = "402".
            message = InnerMessage(body=b"".join(chunks), content_type=content_type, upstream_status=402)
            status = 200
        else:
            message = InnerMessage(body=b"".join(chunks), content_type=content_type)
        await self._send_sealed(send, opened.reply, status, message)

    async def _send_error(self, send: Send, reply: ReplyContext, status: int, code: str, text: str) -> None:
        message = InnerMessage(body=_error_body(code, text), content_type="application/json")
        await self._send_sealed(send, reply, status, message)

    async def _send_sealed(self, send: Send, reply: ReplyContext, status: int, message: InnerMessage) -> None:
        envelope = seal_response(self.key.private_key, reply, status, message)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", ENCRYPTED_CONTENT_TYPE.encode("ascii")),
                    (_ENCRYPTED, b"1"),
                    (b"content-length", str(len(envelope)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": envelope, "more_body": False})


def _decode_target(values: list[bytes]) -> str | None:
    if len(values) != 1:
        return None
    try:
        target = values[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    return target if target.startswith("/") else None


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


async def _send_plain(send: Send, status: int, code: str, text: str) -> None:
    body = _error_body(code, text)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})
