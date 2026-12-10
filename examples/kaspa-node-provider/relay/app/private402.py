"""kasgate-private-402-v1 seller side for the relay (docs/CONTRACTS.md, Private 402).

The same envelope, key derivation, AAD and inner message as the SDK's reference seller helper
(packages/buyer-sdk/kasgate_client/private402.py and packages/js-client/src/private402-seller.ts):

* Request: `key_req = HKDF-SHA256(X25519(seller_priv, epk), salt = epk || seller_pub,
  info = "kasgate-private-402-v1 req")`.
* Response (HPKE Auth-style, not a signature): a fresh `(rsk, rpk)` per response and
  `key_resp = HKDF-SHA256(X25519(rsk, epk) || X25519(seller_priv, epk),
  salt = rpk || epk || seller_pub, info = "kasgate-private-402-v1 resp")`.
* ChaCha20-Poly1305 with a fresh random 12-byte nonce; every all-zero DH output is rejected.

Nothing here logs, and no exception message carries key material, plaintext or envelope bytes.
Run `python -m app.private402 generate PATH` to create a key file (mode 0600) and
`python -m app.private402 show PATH` to print the public `private_pubkey` and `kid` to publish.
"""

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

SCHEME = "kasgate-private-402-v1"
ENCRYPTED_CONTENT_TYPE = "application/kasgate-encrypted+json"
REQUEST_INFO = b"kasgate-private-402-v1 req"
RESPONSE_INFO = b"kasgate-private-402-v1 resp"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
ENVELOPE_FIELDS = ("v", "kid", "epk", "n", "ct")
REQUEST_H_KEYS = frozenset({"content-type"})
RESPONSE_H_KEYS = frozenset({"content-type", "upstream-status"})

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*$")
_KID_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_STATUS_RE = re.compile(r"^[1-5][0-9]{2}$")
_METHOD_RE = re.compile(r"^[A-Z]+$")
_VISIBLE_ASCII_RE = re.compile(r"^[\x20-\x7e]*$")
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
_ZERO = bytes(KEY_BYTES)


class EnvelopeInvalid(Exception):
    """A malformed or unauthentic envelope; the message never carries key, plaintext or envelope."""


class KeyFileError(Exception):
    """The seller key file is missing, unreadable, too widely readable or malformed."""


# ------------------------------------------------------------------ encodings


def b64url_encode(data: bytes) -> str:
    """Base64url without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: object, *, label: str) -> bytes:
    """Strict base64url without padding: alphabet only, no `=`, canonical (unused bits zero)."""
    if not isinstance(text, str) or _B64URL_RE.fullmatch(text) is None or len(text) % 4 == 1:
        raise EnvelopeInvalid(f"{label} is not base64url without padding")
    try:
        decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise EnvelopeInvalid(f"{label} is not base64url without padding") from exc
    if b64url_encode(decoded) != text:
        raise EnvelopeInvalid(f"{label} is not canonical base64url")
    return decoded


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise EnvelopeInvalid("duplicate JSON key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise EnvelopeInvalid("non-finite JSON number")


def _strict_json_object(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except EnvelopeInvalid:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise EnvelopeInvalid(f"{label} is not UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise EnvelopeInvalid(f"{label} is not a JSON object")
    return value


def _compact(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


# ------------------------------------------------------------------ keys


def compute_kid(pubkey: bytes) -> str:
    """The first 16 lowercase hex chars of SHA-256 over the raw 32-byte X25519 public key."""
    if len(pubkey) != KEY_BYTES:
        raise ValueError("an X25519 public key is 32 bytes")
    return hashlib.sha256(pubkey).hexdigest()[:16]


def public_bytes(key: X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


class SellerKey:
    """The relay's X25519 private key. `repr` shows only the public kid, never the secret."""

    __slots__ = ("_key", "pubkey", "kid")

    def __init__(self, key: X25519PrivateKey) -> None:
        self._key = key
        raw = public_bytes(key)
        self.pubkey: bytes = raw
        self.kid: str = compute_kid(raw)

    def __repr__(self) -> str:
        return f"SellerKey(kid={self.kid!r})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("SellerKey cannot be pickled")

    @property
    def private_key(self) -> X25519PrivateKey:
        return self._key

    def published(self) -> dict[str, Any]:
        """The `private402 = {v, pubkey, kid}` object the gateway publishes for this key."""
        return {"v": 1, "pubkey": self.pubkey.hex(), "kid": self.kid}

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> "SellerKey":
        """Load 64 hex chars (surrounding whitespace ignored) or exactly 32 raw bytes.

        On POSIX the file must not be accessible by group or others, like an SSH key.
        Error messages never include the file's contents.
        """
        file = Path(path)
        try:
            info = file.stat()
            if not stat.S_ISREG(info.st_mode):
                raise KeyFileError(f"Private 402 key file {file} is not a regular file")
            if os.name == "posix" and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise KeyFileError(
                    f"Private 402 key file {file} is accessible by group or others; chmod 600 it"
                )
            raw = file.read_bytes()
        except OSError as exc:
            raise KeyFileError(f"Private 402 key file {file} cannot be read") from exc
        return cls(_parse_key_bytes(raw, file))

    @classmethod
    def generate_file(cls, path: str | os.PathLike[str]) -> "SellerKey":
        """Create a new key as hex in a NEW file with mode 0600; refuses to overwrite."""
        key = X25519PrivateKey.generate()
        file = Path(path)
        try:
            fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise KeyFileError(f"{file} already exists; refusing to overwrite a key file") from exc
        except OSError as exc:
            raise KeyFileError(f"{file} cannot be created") from exc
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(key.private_bytes_raw().hex() + "\n")
        return cls(key)


def _parse_key_bytes(raw: bytes, file: Path) -> X25519PrivateKey:
    if len(raw) == KEY_BYTES:
        if all(byte in _HEX_DIGITS for byte in raw):
            raise KeyFileError(f"{file} holds 32 hex digits: a hex key file needs 64 hex digits")
        return X25519PrivateKey.from_private_bytes(raw)
    try:
        text = raw.strip().decode("ascii")
    except UnicodeDecodeError:
        text = ""
    if _HEX_KEY_RE.fullmatch(text) is None:
        raise KeyFileError(f"{file} must hold 64 hex characters or 32 raw bytes")
    return X25519PrivateKey.from_private_bytes(bytes.fromhex(text))


def x25519(private_key: X25519PrivateKey, peer_public: bytes) -> bytes:
    """X25519 that rejects an all-zero shared secret (low-order peer keys)."""
    if len(peer_public) != KEY_BYTES:
        raise EnvelopeInvalid("X25519 public key must be 32 bytes")
    try:
        shared = private_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    except ValueError:
        raise EnvelopeInvalid("X25519 shared secret is all zero") from None
    if shared == _ZERO:
        raise EnvelopeInvalid("X25519 shared secret is all zero")
    return shared


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, info=info).derive(ikm)


def derive_request_key(shared: bytes, epk: bytes, seller_pub: bytes) -> bytes:
    return _hkdf(shared, epk + seller_pub, REQUEST_INFO)


def derive_response_key(
    dh_ee: bytes, dh_se: bytes, rpk: bytes, epk: bytes, seller_pub: bytes
) -> bytes:
    return _hkdf(dh_ee + dh_se, rpk + epk + seller_pub, RESPONSE_INFO)


# ------------------------------------------------------------------ AAD


def normalize_target(target: str) -> str:
    """The receipt request target: raw path+query with a trailing bare `?` dropped."""
    if not target.startswith("/") or "\n" in target or "\r" in target:
        raise EnvelopeInvalid("request target must be a raw path+query starting with '/'")
    return target[:-1] if target.endswith("?") else target


def _method(method: str) -> str:
    upper = method.upper()
    if _METHOD_RE.fullmatch(upper) is None:
        raise EnvelopeInvalid("method must be letters only")
    return upper


def request_aad(method: str, target: str, kid: str) -> bytes:
    """`kasgate-private-402-v1 LF req LF METHOD LF target LF kid` (UTF-8, no trailing LF)."""
    parts = (SCHEME, "req", _method(method), normalize_target(target), kid)
    return "\n".join(parts).encode()


def response_aad(method: str, target: str, kid: str, status: int, request_envelope: bytes) -> bytes:
    """Request AAD fields plus the decimal outer status and SHA-256 hex of the request envelope."""
    if not 100 <= status <= 599:
        raise EnvelopeInvalid("status must be an HTTP status code")
    digest = hashlib.sha256(request_envelope).hexdigest()
    parts = (SCHEME, "resp", _method(method), normalize_target(target), kid, str(status), digest)
    return "\n".join(parts).encode()


# ------------------------------------------------------------------ envelope and inner message


@dataclass(frozen=True, slots=True)
class Envelope:
    """A decoded `{v, kid, epk, n, ct}`. `epk` is the sender's ephemeral key in both directions."""

    kid: str
    epk: bytes
    nonce: bytes
    ct: bytes = field(repr=False)
    unknown_fields: bool = False

    def to_bytes(self) -> bytes:
        return _compact(
            {
                "v": 1,
                "kid": self.kid,
                "epk": b64url_encode(self.epk),
                "n": b64url_encode(self.nonce),
                "ct": b64url_encode(self.ct),
            }
        )


def parse_envelope(raw: bytes) -> Envelope:
    """Shape check: `v` is the integer 1, 16-hex kid, `epk` 32 bytes, `n` 12, `ct` >= 16.

    Unknown fields are reported in `unknown_fields`; the seller then answers an encrypted 400.
    """
    if not raw:
        raise EnvelopeInvalid("envelope is empty")
    obj = _strict_json_object(raw, label="envelope")
    if any(name not in obj for name in ENVELOPE_FIELDS):
        raise EnvelopeInvalid("envelope is missing a field")
    version = obj["v"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise EnvelopeInvalid("envelope v must be the JSON number 1")
    kid = obj["kid"]
    if not isinstance(kid, str) or _KID_RE.fullmatch(kid) is None:
        raise EnvelopeInvalid("envelope kid must be 16 lowercase hex characters")
    epk = b64url_decode(obj["epk"], label="epk")
    nonce = b64url_decode(obj["n"], label="n")
    ct = b64url_decode(obj["ct"], label="ct")
    if len(epk) != KEY_BYTES or len(nonce) != NONCE_BYTES or len(ct) < TAG_BYTES:
        raise EnvelopeInvalid("envelope field has the wrong length")
    unknown = any(key not in ENVELOPE_FIELDS for key in obj)
    return Envelope(kid=kid, epk=epk, nonce=nonce, ct=ct, unknown_fields=unknown)


@dataclass(frozen=True, slots=True)
class InnerMessage:
    """The plaintext `{"h": {...}, "b": "<base64url>"}` inside an envelope."""

    body: bytes = field(repr=False)
    content_type: str | None = None
    upstream_status: int | None = None

    def to_bytes(self) -> bytes:
        """Response plaintext. `upstream-status` with a non-empty `b` is allowed only for 402."""
        headers: dict[str, str] = {}
        if self.content_type is not None:
            headers["content-type"] = self.content_type
        if self.upstream_status is not None:
            if _STATUS_RE.fullmatch(str(self.upstream_status)) is None:
                raise EnvelopeInvalid("upstream-status must be an HTTP status code")
            if self.upstream_status != 402 and self.body:
                raise EnvelopeInvalid("b must be empty when upstream-status is not 402")
            headers["upstream-status"] = str(self.upstream_status)
        return _compact({"h": headers, "b": b64url_encode(self.body)})


def decode_request_inner(raw: bytes) -> InnerMessage:
    """Strict request `{h, b}`: `h` may hold only a string `content-type`."""
    obj = _strict_json_object(raw, label="inner message")
    if set(obj) != {"h", "b"}:
        raise EnvelopeInvalid("inner message must have exactly h and b")
    headers = obj["h"]
    if not isinstance(headers, dict):
        raise EnvelopeInvalid("h must be an object")
    if any(key not in REQUEST_H_KEYS for key in headers):
        raise EnvelopeInvalid("h carries a key that is not allowed")
    content_type = headers.get("content-type")
    if content_type is not None and (
        not isinstance(content_type, str) or _VISIBLE_ASCII_RE.fullmatch(content_type) is None
    ):
        raise EnvelopeInvalid("content-type must be visible ASCII")
    return InnerMessage(body=b64url_decode(obj["b"], label="b"), content_type=content_type)


# ------------------------------------------------------------------ seller operations


@dataclass(frozen=True, slots=True)
class ReplyContext:
    """What the seller needs to encrypt a response (including its own error) to one request."""

    method: str
    target: str
    kid: str
    epk: bytes
    request_envelope: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class OpenedRequest:
    reply: ReplyContext
    message: InnerMessage = field(repr=False)


class SellerEnvelopeError(EnvelopeInvalid):
    """A rejected request envelope; `reply` is set when an encrypted error can be returned."""

    def __init__(self, reason: str, reply: ReplyContext | None) -> None:
        super().__init__(reason)
        self.reply = reply


def open_request(key: SellerKey, method: str, target: str, raw: bytes) -> OpenedRequest:
    """Open a request envelope, following CONTRACTS for which errors can still be encrypted.

    Plaintext error (`reply is None`): unparseable envelope, bad `epk` or all-zero DH, or a kid that
    is not this seller's. Encrypted error: unknown envelope fields, AEAD failure or a bad `h`.
    """
    try:
        upper = _method(method)
        normalized = normalize_target(target)
        envelope = parse_envelope(raw)
        shared = x25519(key.private_key, envelope.epk)
    except EnvelopeInvalid as exc:
        raise SellerEnvelopeError(str(exc), None) from None
    if envelope.kid != key.kid:
        raise SellerEnvelopeError("envelope kid is not this seller's kid", None)
    reply = ReplyContext(
        method=upper, target=normalized, kid=envelope.kid, epk=envelope.epk, request_envelope=raw
    )
    if envelope.unknown_fields:
        raise SellerEnvelopeError("envelope carries unknown fields", reply)
    try:
        request_key = derive_request_key(shared, envelope.epk, key.pubkey)
        aad = request_aad(upper, normalized, envelope.kid)
        plaintext = ChaCha20Poly1305(request_key).decrypt(envelope.nonce, envelope.ct, aad)
        message = decode_request_inner(plaintext)
    except InvalidTag:
        raise SellerEnvelopeError("AEAD authentication failed", reply) from None
    except EnvelopeInvalid as exc:
        raise SellerEnvelopeError(str(exc), reply) from None
    return OpenedRequest(reply=reply, message=message)


def seal_response(
    key: SellerKey,
    reply: ReplyContext,
    status: int,
    message: InnerMessage,
    *,
    ephemeral_key: X25519PrivateKey | None = None,
    nonce: bytes | None = None,
) -> bytes:
    """HPKE Auth-style response envelope bound to the request envelope bytes and the outer status.

    `ephemeral_key` and `nonce` exist only for deterministic test vectors.
    """
    rsk = ephemeral_key if ephemeral_key is not None else X25519PrivateKey.generate()
    rpk = public_bytes(rsk)
    dh_ee = x25519(rsk, reply.epk)
    dh_se = x25519(key.private_key, reply.epk)
    response_key = derive_response_key(dh_ee, dh_se, rpk, reply.epk, key.pubkey)
    n = nonce if nonce is not None else os.urandom(NONCE_BYTES)
    if len(n) != NONCE_BYTES:
        raise ValueError("nonce must be 12 bytes")
    aad = response_aad(reply.method, reply.target, reply.kid, status, reply.request_envelope)
    ct = ChaCha20Poly1305(response_key).encrypt(n, message.to_bytes(), aad)
    return Envelope(kid=reply.kid, epk=rpk, nonce=n, ct=ct).to_bytes()


# ------------------------------------------------------------------ CLI (public values only)


def main(argv: list[str]) -> int:
    """`generate PATH` writes a new 0600 key file; `show PATH` prints only the public values."""
    if len(argv) != 2 or argv[0] not in ("generate", "show"):
        print("usage: python -m app.private402 {generate|show} PATH", file=sys.stderr)
        return 2
    try:
        if argv[0] == "generate":
            key = SellerKey.generate_file(argv[1])
        else:
            key = SellerKey.from_file(argv[1])
    except KeyFileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"private_pubkey={key.pubkey.hex()}")
    print(f"kid={key.kid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
