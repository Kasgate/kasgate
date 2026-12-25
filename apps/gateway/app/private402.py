"""kasgate-private-402-v1 (Phase 4A PR 2, testnet-10): the gateway side of Private 402.

The gateway never decrypts. It publishes the seller's X25519 key (`private402`), routes encrypted calls blind after
a shape-only envelope check, and forwards `X-KasGate-Encrypted` and its own `X-KasGate-Request-Target` upstream.
Per-session and per-channel HD-derived receive addresses (and X-KasGate-Private-Index) live in app.private_hd
(Phase 4A PR 3).
"""

import base64
import hashlib
import json
import re
from collections.abc import Iterable, MutableMapping
from typing import Any, Final, Literal

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.responses import Response

from app.models import Endpoint, PriceCurrency
from app.schemas import Private402Metadata

HEADER_ENCRYPTED: Final = "X-KasGate-Encrypted"
HEADER_REQUEST_TARGET: Final = "X-KasGate-Request-Target"
HEADER_PRIVATE_INDEX: Final = "X-KasGate-Private-Index"
ENCRYPTED_CONTENT_TYPE: Final = "application/kasgate-encrypted+json"
PRIVATE_402_NETWORK: Final = "kaspa:testnet-10"
# Headers a client may never set for the upstream: the gateway strips every copy and adds its own where defined.
PRIVATE_FORWARDED_HEADERS: Final[frozenset[str]] = frozenset(
    {HEADER_ENCRYPTED.lower(), HEADER_REQUEST_TARGET.lower(), HEADER_PRIVATE_INDEX.lower()}
)
PRIVATE_UNSUPPORTED_METHODS: Final[frozenset[str]] = frozenset({"HEAD", "OPTIONS"})

ENVELOPE_EPK_BYTES: Final = 32
ENVELOPE_NONCE_BYTES: Final = 12
ENVELOPE_TAG_BYTES: Final = 16
_BASE64URL_RE: Final = re.compile(r"[A-Za-z0-9_-]*")

# Base58Check version bytes of Kaspa extended keys (rusty-kaspa / kaspa 2.1.0).
_XPUB_VERSIONS: Final[dict[bytes, str]] = {bytes.fromhex("038f332e"): "kpub", bytes.fromhex("0390a241"): "ktub"}
_XPRV_VERSIONS: Final[frozenset[bytes]] = frozenset({bytes.fromhex("038f2ef4"), bytes.fromhex("03909e07")})
_XPUB_MAX_LENGTH: Final = 200
_XPUB_DEPTH: Final = 3
_XPUB_ACCOUNT_CHILD: Final = 0x80000000
_BASE58_ALPHABET: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class PrivateConfigError(Exception):
    """A Private 402 endpoint setting the contract refuses: 422 with a machine-readable `error` code."""

    def __init__(self, error: str, message: str) -> None:
        super().__init__(message)
        self.status_code = 422
        self.error = error
        self.message = message


class EnvelopeShapeError(ValueError):
    """Not a well-formed kasgate-private-402-v1 envelope for this endpoint (400 private_envelope_invalid)."""


# ---------------------------------------------------------------- metadata


def private_kid(pubkey_hex: str) -> str:
    """First 16 lowercase hex chars of SHA-256 over the raw 32 pubkey bytes (not over the hex string)."""
    return hashlib.sha256(bytes.fromhex(pubkey_hex)).hexdigest()[:16]


def private402_metadata(endpoint: Endpoint) -> Private402Metadata | None:
    """The published `private402` object, or None when Private 402 is disabled (then the field is omitted)."""
    if not endpoint.private_402_enabled or endpoint.private_pubkey is None:
        return None
    return Private402Metadata(v=1, pubkey=endpoint.private_pubkey, kid=private_kid(endpoint.private_pubkey))


PayToMode = Literal["static", "per_request_402"]


def pay_to_mode_for(endpoint: Endpoint) -> PayToMode:
    """'per_request_402' when Private 402 is enabled (pay the payTo of the live 402 challenge), else 'static'."""
    return "per_request_402" if private402_metadata(endpoint) is not None else "static"


def attach_private402(response: Response, metadata: Private402Metadata) -> Response:
    """Mirror `private402` into the additive top-level `extensions.kasgate` object of a 402 JSON body.

    Other `extensions` members are kept. A body that is not a JSON object is returned unchanged.
    """
    try:
        document = json.loads(bytes(response.body))
    except ValueError:
        return response
    if not isinstance(document, dict):
        return response
    extensions = document.get("extensions")
    extensions = dict(extensions) if isinstance(extensions, dict) else {}
    kasgate = extensions.get("kasgate")
    kasgate = dict(kasgate) if isinstance(kasgate, dict) else {}
    kasgate["private402"] = metadata.model_dump(mode="json")
    extensions["kasgate"] = kasgate
    document["extensions"] = extensions
    response.body = json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    response.headers["content-length"] = str(len(response.body))
    return response


# ---------------------------------------------------------------- request side


def encrypted_flag(values: Iterable[str]) -> bool:
    """`X-KasGate-Encrypted` is exactly one copy whose value is exactly `1`; any other value or count is absent."""
    return list(values) == ["1"]


def raw_headers_encrypted(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """`encrypted_flag` over raw ASGI header pairs (names are lowercase in ASGI)."""
    name = HEADER_ENCRYPTED.lower().encode("latin-1")
    return encrypted_flag(value.decode("latin-1") for key, value in headers if key.lower() == name)


def request_target(scope: MutableMapping[str, Any]) -> str:
    """The normalized request target receipts hash: raw path + `?query`, a trailing bare `?` dropped, no host."""
    raw_path = scope.get("raw_path")
    path = raw_path.decode("latin-1").split("?", 1)[0] if isinstance(raw_path, bytes) else str(scope.get("path", ""))
    query = scope.get("query_string", b"")
    query_text = query.decode("latin-1") if isinstance(query, bytes) else ""
    return path + (f"?{query_text}" if query_text else "")


def private_upstream_headers(headers: list[tuple[str, str]], target: str, *, encrypted: bool) -> list[tuple[str, str]]:
    """Drop every copy of the private routing headers (client or merchant supplied), then add the gateway's own."""
    kept = [(name, value) for name, value in headers if name.lower() not in PRIVATE_FORWARDED_HEADERS]
    if encrypted:
        kept += [(HEADER_ENCRYPTED, "1"), (HEADER_REQUEST_TARGET, target)]
    return kept


def _b64url_decode(value: object, field: str) -> bytes:
    if not isinstance(value, str) or _BASE64URL_RE.fullmatch(value) is None or len(value) % 4 == 1:
        raise EnvelopeShapeError(f"{field} is not base64url without padding")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != value:
        raise EnvelopeShapeError(f"{field} is not canonical base64url")
    return decoded


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _value in pairs]
    if len(keys) != len(set(keys)):
        raise EnvelopeShapeError("envelope has duplicate keys")
    return dict(pairs)


def check_envelope_shape(body: bytes, expected_kid: str) -> None:
    """Shape only, no decryption: UTF-8 JSON object, `v == 1`, the endpoint's kid, and the decoded field lengths.

    Unknown fields are ignored (the seller rejects them); duplicate keys are refused so the gateway and the seller
    cannot read different values from the same bytes.
    """
    if not body:
        raise EnvelopeShapeError("encrypted request body is empty")
    try:
        document = json.loads(body.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, EnvelopeShapeError):
            raise
        raise EnvelopeShapeError("envelope is not UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise EnvelopeShapeError("envelope is not a JSON object")
    version = document.get("v")
    if type(version) is not int or version != 1:
        raise EnvelopeShapeError("envelope v must be 1")
    if document.get("kid") != expected_kid:
        raise EnvelopeShapeError("envelope kid does not match this endpoint")
    if len(_b64url_decode(document.get("epk"), "epk")) != ENVELOPE_EPK_BYTES:
        raise EnvelopeShapeError("epk must be 32 bytes")
    if len(_b64url_decode(document.get("n"), "n")) != ENVELOPE_NONCE_BYTES:
        raise EnvelopeShapeError("n must be 12 bytes")
    if len(_b64url_decode(document.get("ct"), "ct")) < ENVELOPE_TAG_BYTES:
        raise EnvelopeShapeError("ct must be at least 16 bytes")


# ---------------------------------------------------------------- endpoint settings


def _base58check_decode(value: str) -> bytes:
    number = 0
    for char in value:
        index = _BASE58_ALPHABET.find(char)
        if index < 0:
            raise ValueError("not base58")
        number = number * 58 + index
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big")
    raw = b"\x00" * (len(value) - len(value.lstrip("1"))) + raw
    if len(raw) < 5:
        raise ValueError("too short")
    payload, checksum = raw[:-4], raw[-4:]
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != checksum:
        raise ValueError("bad checksum")
    return payload


def validate_hd_xpub(value: str) -> None:
    """Account-level (`m/44'/111111'/0'`) watch-only kpub/ktub; every failure is 422 private_hd_xpub_invalid."""

    def invalid(reason: str) -> PrivateConfigError:
        return PrivateConfigError("private_hd_xpub_invalid", f"private_hd_xpub {reason}")

    if not value or len(value) > _XPUB_MAX_LENGTH or not value.isascii():
        raise invalid("is not a Base58Check extended public key")
    try:
        payload = _base58check_decode(value)
    except ValueError as exc:
        raise invalid("is not a Base58Check extended public key") from exc
    if len(payload) != 78:
        raise invalid("is not a Base58Check extended public key")
    version, depth, child, key = payload[:4], payload[4], payload[9:13], payload[45:78]
    if version in _XPRV_VERSIONS or key[0] == 0:
        raise invalid("is an extended private key; send the watch-only kpub/ktub")
    prefix = _XPUB_VERSIONS.get(version)
    if prefix is None or not value.startswith(prefix):
        raise invalid("must start with kpub or ktub")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), key)
    except ValueError as exc:
        raise invalid("does not carry a valid secp256k1 public key") from exc
    if depth != _XPUB_DEPTH or int.from_bytes(child, "big") != _XPUB_ACCOUNT_CHILD:
        raise invalid("must be the account-level key m/44'/111111'/0' (depth 3, child_number 0x80000000)")


def hd_xpub_identity(value: str) -> bytes:
    """The chain code plus the key (payload bytes 13..77). The version bytes (kpub or ktub) and the parent
    fingerprint (bytes 5..8) are left out: derivation ignores both, so either form or a changed fingerprint is the
    same account and derives the same addresses. Depth and child number are fixed by validation.
    Call only on a value that passed `validate_hd_xpub`."""
    return _base58check_decode(value)[13:78]


def check_private_config(
    *,
    enabled: bool,
    pubkey: str | None,
    hd_xpub: str | None,
    network: str,
    price_currency: PriceCurrency,
    pricing_mode: str,
) -> None:
    """Enable rules for the merged endpoint row. Raises PrivateConfigError (422)."""
    if hd_xpub is not None:
        validate_hd_xpub(hd_xpub)
    if not enabled:
        return
    if network != PRIVATE_402_NETWORK:
        raise PrivateConfigError("private_testnet_only", "Private 402 is available on kaspa:testnet-10 only")
    if price_currency is not PriceCurrency.KAS or pricing_mode != "flat":
        raise PrivateConfigError("private_unsupported", "Private 402 supports fixed-price KAS endpoints only")
    if pubkey is None or hd_xpub is None:
        raise PrivateConfigError(
            "private_keys_required", "enabling Private 402 requires private_pubkey and private_hd_xpub"
        )
