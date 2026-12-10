"""kasgate-private-402-v1 (CONTRACTS, Phase 4A): envelope, key derivation, AAD and the inner message.

Primitives: X25519, HKDF-SHA256, ChaCha20-Poly1305 (from `cryptography`).

* Request: the buyer seals with a fresh ephemeral key `(esk, epk)` and nonce.
  `key_req = HKDF(X25519(esk, seller_pub), salt = epk || seller_pub, info = "kasgate-private-402-v1 req")`.
* Response (HPKE Auth-style, not a signature): the seller seals with a fresh `(rsk, rpk)`.
  `key_resp = HKDF(dh_ee || dh_se, salt = rpk || epk || seller_pub, info = "kasgate-private-402-v1 resp")`
  with `dh_ee = X25519(rsk, epk) = X25519(esk, rpk)` and `dh_se = X25519(seller_priv, epk) = X25519(esk, seller_pub)`,
  so only the holder of the seller's private key can produce a response the buyer accepts.
* Every DH output that is all zero is rejected.

Nothing in this module logs, and no exception message carries key material, plaintext or envelope bytes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, StrictBytes, StrictInt, StrictStr, field_validator, model_validator

from .exceptions import PrivateEnvelopeInvalid, PrivateKeyMismatch
from .receipt import normalize_request_target

PRIVATE_SCHEME = "kasgate-private-402-v1"
PRIVATE_VERSION = 1
HEADER_ENCRYPTED = "X-KasGate-Encrypted"
HEADER_REQUEST_TARGET = "X-KasGate-Request-Target"
HEADER_PRIVATE_INDEX = "X-KasGate-Private-Index"
ENCRYPTED_CONTENT_TYPE = "application/kasgate-encrypted+json"
PRIVATE_EXTENSION = "kasgate_private"
"""`response.extensions` key of the `PrivateCallInfo` attached to a decrypted private response."""

REQUEST_INFO = b"kasgate-private-402-v1 req"
RESPONSE_INFO = b"kasgate-private-402-v1 resp"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
ENVELOPE_FIELDS = ("v", "kid", "epk", "n", "ct")
REQUEST_H_KEYS = frozenset({"content-type"})
RESPONSE_H_KEYS = frozenset({"content-type", "upstream-status"})
UNSUPPORTED_METHODS = frozenset({"HEAD", "OPTIONS"})

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*$")
_KID_RE = re.compile(r"^[0-9a-f]{16}$")
_PUBKEY_RE = re.compile(r"^[0-9a-f]{64}$")
_STATUS_RE = re.compile(r"^[1-5][0-9]{2}$")
_METHOD_RE = re.compile(r"^[A-Z]+$")
_ZERO = bytes(KEY_BYTES)


# ------------------------------------------------------------------ encodings


def b64url_encode(data: bytes) -> str:
    """Base64url without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: object, *, label: str = "value") -> bytes:
    """Strict base64url without padding: alphabet only, no `=`, and canonical (unused bits zero)."""
    if not isinstance(text, str) or _B64URL_RE.fullmatch(text) is None or len(text) % 4 == 1:
        raise PrivateEnvelopeInvalid(f"{label} is not base64url without padding")
    try:
        decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise PrivateEnvelopeInvalid(f"{label} is not base64url without padding") from exc
    if b64url_encode(decoded) != text:
        raise PrivateEnvelopeInvalid(f"{label} is not canonical base64url")
    return decoded


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PrivateEnvelopeInvalid("duplicate JSON key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise PrivateEnvelopeInvalid("non-finite JSON number")


def _strict_json_object(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        value = json.loads(text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant)
    except PrivateEnvelopeInvalid:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PrivateEnvelopeInvalid(f"{label} is not UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise PrivateEnvelopeInvalid(f"{label} is not a JSON object")
    return value


def _compact(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# ------------------------------------------------------------------ published key (private402 metadata)


def compute_kid(pubkey: bytes) -> str:
    """The first 16 lowercase hex chars of SHA-256 over the raw 32-byte X25519 public key."""
    if len(pubkey) != KEY_BYTES:
        raise PrivateKeyMismatch("private402 pubkey must be 32 bytes")
    return hashlib.sha256(pubkey).hexdigest()[:16]


class Private402Info(BaseModel):
    """The published `private402 = {v: 1, pubkey, kid}` object of an endpoint.

    Validation is the buyer check of CONTRACTS: `pubkey` is 64 lowercase hex (32 bytes) and `kid` equals
    the first 16 lowercase hex chars of SHA-256(raw pubkey). Unknown keys are ignored.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    v: Literal[1]
    pubkey: StrictStr
    kid: StrictStr

    @field_validator("v", mode="before")
    @classmethod
    def _version(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("v must be the JSON number 1")
        return value

    @field_validator("pubkey")
    @classmethod
    def _pubkey(cls, value: str) -> str:
        if _PUBKEY_RE.fullmatch(value) is None:
            raise ValueError("pubkey must be 64 lowercase hex characters (32 bytes)")
        return value

    @field_validator("kid")
    @classmethod
    def _kid(cls, value: str) -> str:
        if _KID_RE.fullmatch(value) is None:
            raise ValueError("kid must be 16 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _kid_matches(self) -> Private402Info:
        if compute_kid(bytes.fromhex(self.pubkey)) != self.kid:
            raise ValueError("kid is not the first 16 hex chars of SHA-256(pubkey)")
        return self

    @property
    def pubkey_bytes(self) -> bytes:
        return bytes.fromhex(self.pubkey)

    @classmethod
    def from_pubkey(cls, pubkey: bytes) -> Private402Info:
        return cls(v=1, pubkey=pubkey.hex(), kid=compute_kid(pubkey))


def parse_private402(value: object, *, source: str) -> Private402Info:
    """Validate one published copy; a malformed copy fails closed with `PrivateKeyMismatch`."""
    try:
        return Private402Info.model_validate(value)
    except ValueError as exc:
        raise PrivateKeyMismatch(f"private402 in {source} is invalid: {_first_error(exc)}") from None


def _first_error(exc: ValueError) -> str:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        listed = errors()
        if listed:
            return str(listed[0].get("msg", "invalid"))
    return "invalid"


def check_pin(info: Private402Info, pin: str) -> None:
    """A pin is a 64-hex pubkey or a 16-hex kid supplied out of band; a differing published key fails closed."""
    if len(pin) == 64:
        if info.pubkey != pin:
            raise PrivateKeyMismatch("published private402 pubkey differs from the pinned pubkey")
    elif info.kid != pin:
        raise PrivateKeyMismatch("published private402 kid differs from the pinned kid")


def normalize_pin(pin: object) -> str:
    if not isinstance(pin, str):
        raise ValueError("a private402 pin must be a string")
    value = pin.strip().lower()
    if _PUBKEY_RE.fullmatch(value) is None and _KID_RE.fullmatch(value) is None:
        raise ValueError("a private402 pin must be a 64-hex pubkey or a 16-hex kid")
    return value


def merge_copies(copies: list[tuple[str, Private402Info]]) -> Private402Info | None:
    """The one published key, or `PrivateKeyMismatch` when visible copies differ."""
    if not copies:
        return None
    first_source, first = copies[0]
    for source, other in copies[1:]:
        if (other.v, other.pubkey, other.kid) != (first.v, first.pubkey, first.kid):
            raise PrivateKeyMismatch(f"private402 in {source} differs from the copy in {first_source}")
    return first


# ------------------------------------------------------------------ X25519 / HKDF


def public_bytes(key: X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def x25519(private_key: X25519PrivateKey, peer_public: bytes) -> bytes:
    """X25519 that rejects an all-zero shared secret (low-order peer keys)."""
    if len(peer_public) != KEY_BYTES:
        raise PrivateEnvelopeInvalid("X25519 public key must be 32 bytes")
    try:
        shared = private_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    except ValueError:
        raise PrivateEnvelopeInvalid("X25519 shared secret is all zero") from None
    if shared == _ZERO:
        raise PrivateEnvelopeInvalid("X25519 shared secret is all zero")
    return shared


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, info=info).derive(ikm)


def derive_request_key(shared: bytes, epk: bytes, seller_pub: bytes) -> bytes:
    return _hkdf(shared, epk + seller_pub, REQUEST_INFO)


def derive_response_key(dh_ee: bytes, dh_se: bytes, rpk: bytes, epk: bytes, seller_pub: bytes) -> bytes:
    return _hkdf(dh_ee + dh_se, rpk + epk + seller_pub, RESPONSE_INFO)


# ------------------------------------------------------------------ AAD


def _aad_method(method: str) -> str:
    upper = method.upper()
    if _METHOD_RE.fullmatch(upper) is None:
        raise PrivateEnvelopeInvalid("method must be an HTTP token")
    return upper


def _aad_target(target: str) -> str:
    if not target.startswith("/") or "\n" in target or "\r" in target:
        raise PrivateEnvelopeInvalid("request target must be a raw path+query starting with '/'")
    return normalize_request_target(target)


def validate_method(method: str) -> str:
    """Uppercase HTTP method token, or PrivateEnvelopeInvalid."""
    return _aad_method(method)


def validate_target(target: str) -> str:
    """Normalized raw path+query (leading slash, no CR/LF, trailing bare ? dropped) or PrivateEnvelopeInvalid."""
    return _aad_target(target)


def request_aad(method: str, target: str, kid: str) -> bytes:
    """`kasgate-private-402-v1 \n req \n METHOD \n target \n kid` (UTF-8, LF, no trailing LF)."""
    return "\n".join((PRIVATE_SCHEME, "req", _aad_method(method), _aad_target(target), kid)).encode("utf-8")


def response_aad(method: str, target: str, kid: str, status: int, request_envelope: bytes) -> bytes:
    """Request AAD fields plus the decimal status and the lowercase SHA-256 hex of the exact request envelope."""
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        raise PrivateEnvelopeInvalid("status must be an HTTP status code")
    digest = hashlib.sha256(request_envelope).hexdigest()
    parts = (PRIVATE_SCHEME, "resp", _aad_method(method), _aad_target(target), kid, str(status), digest)
    return "\n".join(parts).encode("utf-8")


# ------------------------------------------------------------------ envelope


@dataclass(frozen=True, slots=True)
class Envelope:
    """A decoded `{v, kid, epk, n, ct}` envelope. `epk` is the sender's ephemeral key in both directions."""

    kid: str
    epk: bytes
    nonce: bytes
    ct: bytes
    unknown_fields: tuple[str, ...] = ()

    def to_bytes(self) -> bytes:
        """Compact JSON in the CONTRACTS field order `v, kid, epk, n, ct`."""
        return _compact(
            {
                "v": PRIVATE_VERSION,
                "kid": self.kid,
                "epk": b64url_encode(self.epk),
                "n": b64url_encode(self.nonce),
                "ct": b64url_encode(self.ct),
            }
        )


def parse_envelope(raw: bytes, *, allow_unknown_fields: bool = False) -> Envelope:
    """Parse and shape-check an envelope: `v == 1`, 16-hex kid, `epk` 32 bytes, `n` 12, `ct` >= 16.

    The seller rejects unknown fields (`allow_unknown_fields=False`); the gateway shape check ignores them.
    """
    if not raw:
        raise PrivateEnvelopeInvalid("envelope is empty")
    obj = _strict_json_object(raw, label="envelope")
    missing = [name for name in ENVELOPE_FIELDS if name not in obj]
    if missing:
        raise PrivateEnvelopeInvalid(f"envelope is missing {', '.join(missing)}")
    unknown = tuple(sorted(key for key in obj if key not in ENVELOPE_FIELDS))
    if unknown and not allow_unknown_fields:
        raise PrivateEnvelopeInvalid("envelope carries unknown fields")
    version = obj["v"]
    if isinstance(version, bool) or not isinstance(version, int) or version != PRIVATE_VERSION:
        raise PrivateEnvelopeInvalid("envelope v must be the JSON number 1")
    kid = obj["kid"]
    if not isinstance(kid, str) or _KID_RE.fullmatch(kid) is None:
        raise PrivateEnvelopeInvalid("envelope kid must be 16 lowercase hex characters")
    epk = b64url_decode(obj["epk"], label="epk")
    nonce = b64url_decode(obj["n"], label="n")
    ct = b64url_decode(obj["ct"], label="ct")
    if len(epk) != KEY_BYTES:
        raise PrivateEnvelopeInvalid("epk must be 32 bytes")
    if len(nonce) != NONCE_BYTES:
        raise PrivateEnvelopeInvalid("n must be 12 bytes")
    if len(ct) < TAG_BYTES:
        raise PrivateEnvelopeInvalid("ct must be at least 16 bytes")
    return Envelope(kid=kid, epk=epk, nonce=nonce, ct=ct, unknown_fields=unknown)


# ------------------------------------------------------------------ inner message {h, b}


@dataclass(frozen=True, slots=True)
class InnerMessage:
    """The plaintext `{"h": {...}, "b": "<base64url>"}` inside an envelope."""

    body: bytes = field(repr=False)
    content_type: str | None = None
    upstream_status: int | None = None

    def to_bytes(self, *, response: bool) -> bytes:
        headers: dict[str, str] = {}
        if self.content_type is not None:
            headers["content-type"] = self.content_type
        if self.upstream_status is not None:
            if not response:
                raise PrivateEnvelopeInvalid("upstream-status is allowed in responses only")
            if _STATUS_RE.fullmatch(str(self.upstream_status)) is None:
                raise PrivateEnvelopeInvalid("upstream-status must be an HTTP status code")
            if self.upstream_status != 402 and self.body:
                raise PrivateEnvelopeInvalid("b must be empty when upstream-status is not 402")
            headers["upstream-status"] = str(self.upstream_status)
        return _compact({"h": headers, "b": b64url_encode(self.body)})


def decode_inner(raw: bytes, *, response: bool) -> InnerMessage:
    """Strict `{h, b}` decode: only `content-type` (and `upstream-status` in responses), all strings."""
    obj = _strict_json_object(raw, label="inner message")
    if set(obj) != {"h", "b"}:
        raise PrivateEnvelopeInvalid("inner message must have exactly h and b")
    headers = obj["h"]
    if not isinstance(headers, dict):
        raise PrivateEnvelopeInvalid("h must be an object")
    allowed = RESPONSE_H_KEYS if response else REQUEST_H_KEYS
    if any(key not in allowed for key in headers):
        raise PrivateEnvelopeInvalid("h carries a key that is not allowed")
    if any(not isinstance(value, str) for value in headers.values()):
        raise PrivateEnvelopeInvalid("h values must be strings")
    content_type = headers.get("content-type")
    upstream_raw = headers.get("upstream-status")
    upstream: int | None = None
    if upstream_raw is not None:
        if _STATUS_RE.fullmatch(upstream_raw) is None:
            raise PrivateEnvelopeInvalid("upstream-status must be a decimal HTTP status")
        upstream = int(upstream_raw)
    if content_type is not None and ("\n" in content_type or "\r" in content_type):
        raise PrivateEnvelopeInvalid("content-type must be a single header line")
    body = b64url_decode(obj["b"], label="b")
    return InnerMessage(body=body, content_type=content_type, upstream_status=upstream)


# ------------------------------------------------------------------ AEAD


def _seal(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    return ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)


def _open(key: bytes, nonce: bytes, ct: bytes, aad: bytes) -> bytes:
    try:
        return ChaCha20Poly1305(key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise PrivateEnvelopeInvalid("AEAD authentication failed") from None


def _fixed_or_random_nonce(nonce: bytes | None) -> bytes:
    if nonce is None:
        return os.urandom(NONCE_BYTES)
    if len(nonce) != NONCE_BYTES:
        raise ValueError("nonce must be 12 bytes")
    return nonce


# ------------------------------------------------------------------ buyer side


@dataclass(frozen=True, slots=True)
class SealedRequest:
    """One sealed request. Holds the ephemeral secret needed to open its response; never logged or repr'd."""

    envelope: bytes = field(repr=False)
    method: str
    target: str
    kid: str
    seller_pub: bytes = field(repr=False)
    _esk: X25519PrivateKey = field(repr=False)

    @property
    def epk(self) -> bytes:
        return public_bytes(self._esk)

    @property
    def envelope_sha256(self) -> str:
        return hashlib.sha256(self.envelope).hexdigest()


def seal_request(
    info: Private402Info,
    method: str,
    target: str,
    message: InnerMessage,
    *,
    ephemeral_key: X25519PrivateKey | None = None,
    nonce: bytes | None = None,
) -> SealedRequest:
    """Encrypt a request to the seller's published key with a fresh `(esk, epk)` and nonce.

    `ephemeral_key` and `nonce` exist only for deterministic test vectors; production calls leave them unset.
    """
    if message.upstream_status is not None:
        raise PrivateEnvelopeInvalid("upstream-status is allowed in responses only")
    upper = _aad_method(method)
    if upper in UNSUPPORTED_METHODS:
        raise PrivateEnvelopeInvalid(f"{upper} cannot carry a Private 402 envelope")
    normalized = _aad_target(target)
    esk = ephemeral_key if ephemeral_key is not None else X25519PrivateKey.generate()
    epk = public_bytes(esk)
    seller_pub = info.pubkey_bytes
    key = derive_request_key(x25519(esk, seller_pub), epk, seller_pub)
    n = _fixed_or_random_nonce(nonce)
    ct = _seal(key, n, message.to_bytes(response=False), request_aad(upper, normalized, info.kid))
    envelope = Envelope(kid=info.kid, epk=epk, nonce=n, ct=ct).to_bytes()
    return SealedRequest(
        envelope=envelope, method=upper, target=normalized, kid=info.kid, seller_pub=seller_pub, _esk=esk
    )


def open_response(sealed: SealedRequest, status: int, raw: bytes) -> InnerMessage:
    """Verify and decrypt a response envelope against the exact request it answers and its HTTP status."""
    envelope = parse_envelope(raw, allow_unknown_fields=False)
    if envelope.kid != sealed.kid:
        raise PrivateEnvelopeInvalid("response kid does not echo the request kid")
    dh_ee = x25519(sealed._esk, envelope.epk)
    dh_se = x25519(sealed._esk, sealed.seller_pub)
    key = derive_response_key(dh_ee, dh_se, envelope.epk, sealed.epk, sealed.seller_pub)
    aad = response_aad(sealed.method, sealed.target, sealed.kid, status, sealed.envelope)
    message = decode_inner(_open(key, envelope.nonce, envelope.ct, aad), response=True)
    if message.upstream_status is not None:
        # upstream-status is valid only on outer HTTP 200. Only "402" (a handler 402) may carry a body.
        if status != 200:
            raise PrivateEnvelopeInvalid("upstream-status is valid only on HTTP 200")
        if message.upstream_status != 402 and message.body:
            raise PrivateEnvelopeInvalid("b must be empty when upstream-status is not 402")
    return message


class PrivateCallInfo(BaseModel):
    """What a decrypted private call carried on the wire. Attached as `response.extensions['kasgate_private']`.

    `response_envelope` is the exact body the gateway sent (the bytes receipts and `X-KasGate-Response-Hash` cover);
    `request_envelope` is the exact body sent (the `raw_body` of the receipt `request_sha256`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kid: StrictStr
    pubkey: StrictStr
    method: StrictStr
    target: StrictStr
    status: StrictInt
    request_envelope: StrictBytes
    response_envelope: StrictBytes
    upstream_status: StrictInt | None = None
    content_type: StrictStr | None = None

    def __repr__(self) -> str:
        return (
            f"PrivateCallInfo(kid={self.kid!r}, method={self.method!r}, target={self.target!r}, "
            f"status={self.status}, upstream_status={self.upstream_status!r})"
        )

    __str__ = __repr__


# ------------------------------------------------------------------ seller side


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
    message: InnerMessage


class SellerEnvelopeError(PrivateEnvelopeInvalid):
    """A request envelope the seller rejects. `reply` is set when an encrypted error can still be returned."""

    def __init__(self, reason: str, reply: ReplyContext | None) -> None:
        super().__init__(reason)
        self.reply = reply


def open_request(seller_key: X25519PrivateKey, method: str, target: str, raw: bytes) -> OpenedRequest:
    """Seller: strict envelope parse (no unknown fields), kid check, all-zero check, AEAD and `h` validation."""
    try:
        upper = _aad_method(method)
        normalized = _aad_target(target)
        envelope = parse_envelope(raw, allow_unknown_fields=True)
    except PrivateEnvelopeInvalid as exc:
        raise SellerEnvelopeError(str(exc), None) from None
    reply = ReplyContext(method=upper, target=normalized, kid=envelope.kid, epk=envelope.epk, request_envelope=raw)
    seller_pub = public_bytes(seller_key)
    try:
        shared = x25519(seller_key, envelope.epk)
    except PrivateEnvelopeInvalid as exc:
        raise SellerEnvelopeError(str(exc), None) from None
    if envelope.unknown_fields:
        raise SellerEnvelopeError("envelope carries unknown fields", reply)
    if envelope.kid != compute_kid(seller_pub):
        # A buyer that holds a different key cannot open an encrypted error: answer in plaintext.
        raise SellerEnvelopeError("envelope kid is not this seller's kid", None)
    try:
        key = derive_request_key(shared, envelope.epk, seller_pub)
        plaintext = _open(key, envelope.nonce, envelope.ct, request_aad(upper, normalized, envelope.kid))
        message = decode_inner(plaintext, response=False)
    except PrivateEnvelopeInvalid as exc:
        raise SellerEnvelopeError(str(exc), reply) from None
    return OpenedRequest(reply=reply, message=message)


def seal_response(
    seller_key: X25519PrivateKey,
    reply: ReplyContext,
    status: int,
    message: InnerMessage,
    *,
    ephemeral_key: X25519PrivateKey | None = None,
    nonce: bytes | None = None,
) -> bytes:
    """Seller: HPKE Auth-style response envelope bound to the request envelope bytes and the HTTP status.

    `ephemeral_key` and `nonce` exist only for deterministic test vectors.
    """
    rsk = ephemeral_key if ephemeral_key is not None else X25519PrivateKey.generate()
    rpk = public_bytes(rsk)
    seller_pub = public_bytes(seller_key)
    dh_ee = x25519(rsk, reply.epk)
    dh_se = x25519(seller_key, reply.epk)
    key = derive_response_key(dh_ee, dh_se, rpk, reply.epk, seller_pub)
    n = _fixed_or_random_nonce(nonce)
    aad = response_aad(reply.method, reply.target, reply.kid, status, reply.request_envelope)
    ct = _seal(key, n, message.to_bytes(response=True), aad)
    return Envelope(kid=reply.kid, epk=rpk, nonce=n, ct=ct).to_bytes()


def header_is_encrypted(values: list[str]) -> bool:
    """Strict `X-KasGate-Encrypted: 1`: exactly one copy whose value is exactly `1`; anything else is absent."""
    return values == ["1"]
