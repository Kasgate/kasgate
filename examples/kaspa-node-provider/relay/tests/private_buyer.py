"""A minimal buyer side of kasgate-private-402-v1 for the relay tests.

Written straight from docs/CONTRACTS.md with `cryptography`, without app.private402, so the tests
check the relay against an independent implementation (and both against the SDK vectors).
Keys are generated per test; nothing here is a real key.
"""

import base64
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def raw_pub(key: X25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def kid_of(pub: bytes) -> str:
    return hashlib.sha256(pub).hexdigest()[:16]


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(ikm)


def _dh(sk: X25519PrivateKey, pub: bytes) -> bytes:
    return sk.exchange(X25519PublicKey.from_public_bytes(pub))


def _target(target: str) -> str:
    return target[:-1] if target.endswith("?") else target


@dataclass
class Sealed:
    envelope: bytes = field(repr=False)
    method: str
    target: str
    kid: str
    seller_pub: bytes = field(repr=False)
    esk: X25519PrivateKey = field(repr=False)
    plaintext: bytes = field(repr=False)


def inner(body: bytes, content_type: str | None = None, **extra: Any) -> bytes:
    h: dict[str, Any] = {} if content_type is None else {"content-type": content_type}
    obj: dict[str, Any] = {"h": h, "b": b64(body), **extra}
    return json.dumps(obj, separators=(",", ":")).encode()


def seal(
    seller_pub: bytes,
    method: str,
    target: str,
    body: bytes = b"",
    content_type: str | None = None,
    *,
    plaintext: bytes | None = None,
    kid: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> Sealed:
    esk = X25519PrivateKey.generate()
    epk = raw_pub(esk)
    k = kid if kid is not None else kid_of(seller_pub)
    key = _hkdf(_dh(esk, seller_pub), epk + seller_pub, b"kasgate-private-402-v1 req")
    nonce = bytes(range(12))
    pt = plaintext if plaintext is not None else inner(body, content_type)
    aad = "\n".join(["kasgate-private-402-v1", "req", method.upper(), _target(target), k]).encode()
    ct = ChaCha20Poly1305(key).encrypt(nonce, pt, aad)
    env: dict[str, Any] = {"v": 1, "kid": k, "epk": b64(epk), "n": b64(nonce), "ct": b64(ct)}
    env.update(extra_fields or {})
    raw = json.dumps(env, separators=(",", ":")).encode()
    return Sealed(raw, method.upper(), _target(target), k, seller_pub, esk, pt)


def open_response(sealed: Sealed, status: int, raw: bytes) -> dict[str, Any]:
    """Decrypt a response envelope; returns {"h": {...}, "body": bytes}. Raises on any failure."""
    env = json.loads(raw)
    assert set(env) == {"v", "kid", "epk", "n", "ct"} and env["v"] == 1
    assert env["kid"] == sealed.kid
    rpk = unb64(env["epk"])
    epk = raw_pub(sealed.esk)
    ikm = _dh(sealed.esk, rpk) + _dh(sealed.esk, sealed.seller_pub)
    key = _hkdf(ikm, rpk + epk + sealed.seller_pub, b"kasgate-private-402-v1 resp")
    digest = hashlib.sha256(sealed.envelope).hexdigest()
    parts = ["kasgate-private-402-v1", "resp", sealed.method, sealed.target, sealed.kid]
    aad = "\n".join([*parts, str(status), digest]).encode()
    pt = json.loads(ChaCha20Poly1305(key).decrypt(unb64(env["n"]), unb64(env["ct"]), aad))
    assert set(pt) == {"h", "b"}
    return {"h": pt["h"], "body": unb64(pt["b"])}
