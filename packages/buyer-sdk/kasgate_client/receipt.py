"""kasgate-receipt-v1 / -v2: RFC 8785 JCS, BIP-340 tagged-hash verify, and the signed receipt model.

v1 (tag `KasGate-Receipt-v1`) has no network field and was only ever issued on testnet-10, so it verifies only for
`network="kaspa:testnet-10"`. v2 (tag `KasGate-Receipt-v2`) adds the signed `network` and optional `gateway_origin`;
`verify_receipt` requires `network` to equal the verifier's network (and the origin, when one is pinned).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Mapping, Sequence

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from typing_extensions import Self

from .exceptions import ReceiptInvalid

SCHEME = "kasgate-receipt-v1"
RECEIPT_TAG = "KasGate-Receipt-v1"
SCHEME_V2 = "kasgate-receipt-v2"
RECEIPT_TAG_V2 = "KasGate-Receipt-v2"
RECEIPT_TAGS: dict[str, str] = {SCHEME: RECEIPT_TAG, SCHEME_V2: RECEIPT_TAG_V2}
RECEIPT_NETWORKS = frozenset({"kaspa:testnet-10", "kaspa:mainnet"})
# v1 receipts carry no network; they were only ever issued on testnet-10.
V1_RECEIPT_NETWORK = "kaspa:testnet-10"
MAINNET_KUSDT_COVENANT_ID = "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3"
GATEWAY_ORIGIN_RE = re.compile(r"^https?://[a-z0-9.\-]+(?::[0-9]{1,5})?$")
HEX32_RE = re.compile(r"^[0-9a-f]{64}$")
HEX64_RE = re.compile(r"^[0-9a-f]{128}$")
SETTLED_AT_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$")
TXID_RE = re.compile(r"^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
CANONICAL_FIELDS = (
    "endpoint_slug",
    "key_id",
    "request_sha256",
    "response_sha256",
    "response_status",
    "scheme",
    "settled_at",
    "txid",
)
CHANNEL_CANONICAL_FIELDS = (
    "channel_id",
    "endpoint_slug",
    "key_id",
    "payment_kind",
    "request_sha256",
    "response_sha256",
    "response_status",
    "scheme",
    "sequence",
    "settled_at",
    "settled_sompi",
)
PAYMENT_KIND_CHANNEL = "channel"

# secp256k1
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8


def tagged_hash(tag: str, message: bytes) -> bytes:
    """BIP-340 tagged hash: SHA256(SHA256(tag) || SHA256(tag) || message)."""
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    return hashlib.sha256(digest + digest + message).digest()


def jcs_dumps(value: Any) -> bytes:
    """RFC 8785 JCS (UTF-8) for objects, arrays, strings, ints, bools and null."""
    return _jcs(value).encode("utf-8")


def _jcs_string(text: str) -> str:
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _jcs_string(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        raise TypeError("JCS receipts do not use floating-point numbers")
    if isinstance(value, dict):
        keys = sorted(value.keys(), key=lambda k: k.encode("utf-16-be"))
        parts = [_jcs_string(str(k)) + ":" + _jcs(value[k]) for k in keys]
        return "{" + ",".join(parts) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_jcs(item) for item in value) + "]"
    raise TypeError(f"unsupported JCS type: {type(value)!r}")


def _mod_inv(value: int, modulus: int) -> int:
    return pow(value, modulus - 2, modulus)


def _point_add(
    left: tuple[int, int] | None, right: tuple[int, int] | None
) -> tuple[int, int] | None:
    if left is None:
        return right
    if right is None:
        return left
    x1, y1 = left
    x2, y2 = right
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        slope = (3 * x1 * x1) * _mod_inv((2 * y1) % _P, _P) % _P
    else:
        slope = ((y2 - y1) % _P) * _mod_inv((x2 - x1) % _P, _P) % _P
    x3 = (slope * slope - x1 - x2) % _P
    y3 = (slope * (x1 - x3) - y1) % _P
    return x3, y3


def _point_mul(point: tuple[int, int], scalar: int) -> tuple[int, int] | None:
    result: tuple[int, int] | None = None
    acc: tuple[int, int] | None = point
    k = scalar % _N
    while k:
        if k & 1:
            result = _point_add(result, acc)
        acc = _point_add(acc, acc)
        k >>= 1
    return result


def _lift_x(x: int) -> tuple[int, int] | None:
    if x >= _P:
        return None
    y_sq = (pow(x, 3, _P) + 7) % _P
    y = pow(y_sq, (_P + 1) // 4, _P)
    if (y * y) % _P != y_sq:
        return None
    if y & 1:
        y = _P - y
    return x, y


def schnorr_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """BIP-340 Schnorr verify. `message` is the raw bytes fed to the BIP0340/challenge hash."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    point = _lift_x(int.from_bytes(public_key, "big"))
    if point is None:
        return False
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    if r >= _P or s >= _N:
        return False
    e = int.from_bytes(tagged_hash("BIP0340/challenge", signature[:32] + public_key + message), "big") % _N
    r_point = _point_add(_point_mul((_GX, _GY), s), _point_mul(point, (_N - e) % _N))
    if r_point is None or (r_point[1] & 1) or r_point[0] != r:
        return False
    return True


def _check_response_bytes(value: int | None) -> int | None:
    if value is not None and value < 0:
        raise ValueError("response_bytes must be a non-negative integer")
    return value


def _with_response_bytes(
    receipt: DeliveryReceipt | ChannelDeliveryReceipt, fields: dict[str, str | int]
) -> dict[str, str | int]:
    if receipt.response_bytes is not None:
        fields["response_bytes"] = receipt.response_bytes
    return fields


def _check_versioned_fields(scheme: str, network: str | None, gateway_origin: str | None) -> None:
    """v1 carries neither §network§ nor §gateway_origin§ (they would be unsigned); v2 requires a known §network§."""
    if scheme == SCHEME:
        if network is not None or gateway_origin is not None:
            raise ValueError("a kasgate-receipt-v1 carries no network or gateway_origin")
        return
    if network not in RECEIPT_NETWORKS:
        raise ValueError("kasgate-receipt-v2 requires network kaspa:testnet-10 or kaspa:mainnet")
    if gateway_origin is not None and (
        len(gateway_origin) > 255 or GATEWAY_ORIGIN_RE.fullmatch(gateway_origin) is None
    ):
        raise ValueError("gateway_origin must be a lowercase http(s) origin")


def _with_version_fields(
    receipt: DeliveryReceipt | ChannelDeliveryReceipt, fields: dict[str, str | int]
) -> dict[str, str | int]:
    if receipt.scheme == SCHEME_V2 and receipt.network is not None:
        fields["network"] = receipt.network
        if receipt.gateway_origin is not None:
            fields["gateway_origin"] = receipt.gateway_origin
    return fields


class ReceiptSigningPubkey(BaseModel):
    """One entry from GET /.well-known/x402 `receipt_signing_pubkeys`."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    key_id: StrictStr
    pubkey: StrictStr
    valid_from: StrictStr
    valid_until: StrictStr | None = None

    @field_validator("key_id", "pubkey")
    @classmethod
    def _hex32(cls, value: str) -> str:
        if HEX32_RE.fullmatch(value) is None:
            raise ValueError("must be 32-byte lowercase hex")
        return value


class KusdtSettlement(BaseModel):
    """Signed kusdt_settlement block of a Testnet 10 kasgate-receipt-v2 kUSDT (KCC-20) settlement receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    covenant_id: StrictStr
    amount_units: StrictInt
    decimals: StrictInt
    output_index: StrictInt
    txid: StrictStr
    network: StrictStr

    @field_validator("covenant_id")
    @classmethod
    def _covenant_id(cls, value: str) -> str:
        if HEX32_RE.fullmatch(value) is None:
            raise ValueError("kusdt_settlement.covenant_id must be 32-byte lowercase hex")
        if value == MAINNET_KUSDT_COVENANT_ID:
            raise ValueError("mainnet kUSDT covenant_id is not allowed")
        return value

    @field_validator("amount_units")
    @classmethod
    def _amount_units(cls, value: int) -> int:
        if isinstance(value, bool) or value < 1:
            raise ValueError("kusdt_settlement.amount_units must be an integer >= 1")
        return value

    @field_validator("decimals")
    @classmethod
    def _decimals(cls, value: int) -> int:
        if isinstance(value, bool) or value != 6:
            raise ValueError("kusdt_settlement.decimals must be 6")
        return value

    @field_validator("output_index")
    @classmethod
    def _output_index(cls, value: int) -> int:
        if isinstance(value, bool) or value < 0:
            raise ValueError("kusdt_settlement.output_index must be an integer >= 0")
        return value

    @field_validator("txid")
    @classmethod
    def _txid(cls, value: str) -> str:
        if HEX32_RE.fullmatch(value) is None:
            raise ValueError("kusdt_settlement.txid must be 32-byte lowercase hex")
        return value

    @field_validator("network")
    @classmethod
    def _network(cls, value: str) -> str:
        if value != "kaspa:testnet-10":
            raise ValueError("kusdt_settlement.network must be kaspa:testnet-10")
        return value


class DeliveryReceipt(BaseModel):
    """The kasgate-receipt-v1 / -v2 object, including the sibling `gateway_signature` (v2 adds `network` and an
    optional `gateway_origin`, both signed)."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    endpoint_slug: StrictStr
    key_id: StrictStr
    request_sha256: StrictStr
    response_sha256: StrictStr
    response_status: StrictInt
    scheme: StrictStr
    settled_at: StrictStr
    txid: StrictStr
    gateway_signature: StrictStr
    network: StrictStr | None = None
    gateway_origin: StrictStr | None = None
    # KasRelay (kaspa-node) proof-of-delivery binding, signed when present.
    response_bytes: StrictInt | None = None
    # Testnet 10 kUSDT (KCC-20) settlement proof block, v2 only, signed when present.
    kusdt_settlement: KusdtSettlement | None = None

    @field_validator("scheme")
    @classmethod
    def _scheme(cls, value: str) -> str:
        if value not in RECEIPT_TAGS:
            raise ValueError(f"scheme must be {SCHEME} or {SCHEME_V2}")
        return value

    @model_validator(mode="after")
    def _versioned_fields(self) -> Self:
        _check_versioned_fields(self.scheme, self.network, self.gateway_origin)
        if self.kusdt_settlement is not None:
            if self.scheme != SCHEME_V2:
                raise ValueError("kusdt_settlement is only valid on kasgate-receipt-v2")
            if self.kusdt_settlement.network != self.network:
                raise ValueError("kusdt_settlement.network must match receipt network")
            if self.kusdt_settlement.txid != self.txid:
                raise ValueError("kusdt_settlement.txid must match receipt txid")
        return self

    @field_validator("key_id", "request_sha256", "response_sha256")
    @classmethod
    def _hex32(cls, value: str) -> str:
        if HEX32_RE.fullmatch(value) is None:
            raise ValueError("must be 32-byte lowercase hex")
        return value

    @field_validator("gateway_signature")
    @classmethod
    def _sig(cls, value: str) -> str:
        if HEX64_RE.fullmatch(value) is None:
            raise ValueError("gateway_signature must be 64-byte lowercase hex")
        return value

    @field_validator("settled_at")
    @classmethod
    def _settled(cls, value: str) -> str:
        if SETTLED_AT_RE.fullmatch(value) is None:
            raise ValueError("settled_at must be RFC 3339 UTC with milliseconds and a Z suffix")
        return value

    @field_validator("txid")
    @classmethod
    def _txid(cls, value: str) -> str:
        if TXID_RE.fullmatch(value) is None:
            raise ValueError("txid must be a 64-hex tx id or prepaid:<debitId>")
        return value

    @field_validator("response_bytes")
    @classmethod
    def _response_bytes(cls, value: int | None) -> int | None:
        return _check_response_bytes(value)

    def canonical_dict(self) -> dict[str, Any]:
        fields: dict[str, Any] = _with_response_bytes(
            self, _with_version_fields(self, {name: getattr(self, name) for name in CANONICAL_FIELDS})
        )
        if self.kusdt_settlement is not None:
            fields["kusdt_settlement"] = self.kusdt_settlement.model_dump(mode="json")
        return fields

    @property
    def receipt_network(self) -> str:
        """The network the receipt is bound to (v1: testnet-10, the only network v1 was issued on)."""
        return V1_RECEIPT_NETWORK if self.network is None else self.network


class ChannelDeliveryReceipt(BaseModel):
    """The kasgate-receipt-v1 object for a channel-paid call, including sibling `gateway_signature`.

    `txid` is not a field and must be absent from the input; `gateway_signature` is not in the
    signed JCS body. On-chain and prepaid receipts stay on `DeliveryReceipt`.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    channel_id: StrictStr
    endpoint_slug: StrictStr
    key_id: StrictStr
    payment_kind: StrictStr
    request_sha256: StrictStr
    response_sha256: StrictStr
    response_status: StrictInt
    scheme: StrictStr
    sequence: StrictInt
    settled_at: StrictStr
    settled_sompi: StrictInt
    gateway_signature: StrictStr
    network: StrictStr | None = None
    gateway_origin: StrictStr | None = None
    # KasRelay (kaspa-node) proof-of-delivery binding, signed when present.
    response_bytes: StrictInt | None = None

    @field_validator("scheme")
    @classmethod
    def _scheme(cls, value: str) -> str:
        if value not in RECEIPT_TAGS:
            raise ValueError(f"scheme must be {SCHEME} or {SCHEME_V2}")
        return value

    @model_validator(mode="after")
    def _versioned_fields(self) -> Self:
        _check_versioned_fields(self.scheme, self.network, self.gateway_origin)
        return self

    @field_validator("payment_kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        if value != PAYMENT_KIND_CHANNEL:
            raise ValueError("payment_kind must be 'channel'")
        return value

    @field_validator("channel_id", "key_id", "request_sha256", "response_sha256")
    @classmethod
    def _hex32(cls, value: str) -> str:
        if HEX32_RE.fullmatch(value) is None:
            raise ValueError("must be 32-byte lowercase hex")
        return value

    @field_validator("gateway_signature")
    @classmethod
    def _sig(cls, value: str) -> str:
        if HEX64_RE.fullmatch(value) is None:
            raise ValueError("gateway_signature must be 64-byte lowercase hex")
        return value

    @field_validator("settled_at")
    @classmethod
    def _settled(cls, value: str) -> str:
        if SETTLED_AT_RE.fullmatch(value) is None:
            raise ValueError("settled_at must be RFC 3339 UTC with milliseconds and a Z suffix")
        return value

    @field_validator("sequence", "settled_sompi")
    @classmethod
    def _positive_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be an integer >= 1")
        return value

    @field_validator("response_bytes")
    @classmethod
    def _response_bytes(cls, value: int | None) -> int | None:
        return _check_response_bytes(value)

    def canonical_dict(self) -> dict[str, str | int]:
        return _with_response_bytes(
            self,
            _with_version_fields(self, {name: getattr(self, name) for name in CHANNEL_CANONICAL_FIELDS}),
        )

    @property
    def receipt_network(self) -> str:
        """The network the receipt is bound to (v1: testnet-10, the only network v1 was issued on)."""
        return V1_RECEIPT_NETWORK if self.network is None else self.network


class PaymentKasGateExtensions(BaseModel):
    """`extensions.kasgate` on PAYMENT-RESPONSE. Extra keys (e.g. platformFeeSompi) are preserved."""

    model_config = ConfigDict(extra="allow", frozen=True)

    receipt: DeliveryReceipt | None = None
    platformFeeSompi: str | None = None


class PaymentExtensions(BaseModel):
    """x402 `extensions` on PAYMENT-RESPONSE. Extra keys (e.g. kaspa) are preserved."""

    model_config = ConfigDict(extra="allow", frozen=True)

    kasgate: PaymentKasGateExtensions | None = None
    kaspa: Any = None


def normalize_request_target(target: str) -> str:
    """Gateway request target: path + query, with an empty query dropped.

    Matches ``apps/gateway/app/receipts.py`` ``_request_sha256``: the path is the
    raw path with any ``?query`` stripped, and the query is appended only when it
    is non-empty. A trailing bare ``?`` (``/p/foo?``) therefore hashes as
    ``/p/foo``; ``/p/foo?a=1`` is unchanged.
    """
    path, _sep, query = target.partition("?")
    return path + (f"?{query}" if query else "")


def request_sha256(method: str, target: str, raw_body: bytes) -> str:
    """SHA-256 of METHOD + newline + target + newline + sha256(raw_body).hexdigest().

    ``target`` is normalized with ``normalize_request_target`` so the fingerprint
    matches the gateway (a trailing empty ``?`` is dropped).
    """
    body_digest = hashlib.sha256(raw_body).hexdigest()
    normalized = normalize_request_target(target)
    return hashlib.sha256(
        f"{method.upper()}\n{normalized}\n{body_digest}".encode("utf-8")
    ).hexdigest()


def parse_delivery_receipt(value: Any) -> DeliveryReceipt | ChannelDeliveryReceipt:
    """Decode an on-chain/prepaid receipt or a channel-paid receipt.

    The discriminator is `payment_kind`. A channel receipt must have `payment_kind="channel"`
    and must not include `txid`. On-chain and prepaid receipts have no `payment_kind` and still
    require `txid`; their parse path is unchanged.
    """
    if isinstance(value, (DeliveryReceipt, ChannelDeliveryReceipt)):
        return value
    try:
        if isinstance(value, (bytes, bytearray)):
            payload: Any = json.loads(bytes(value))
        elif isinstance(value, str):
            payload = json.loads(value)
        elif isinstance(value, Mapping):
            payload = dict(value)
        else:
            raise ReceiptInvalid("receipt cannot be decoded")
        if not isinstance(payload, dict):
            raise ReceiptInvalid("receipt cannot be decoded")
        # An explicit "kusdt_settlement": null is rejected (the block is omitted when absent, never null).
        if "kusdt_settlement" in payload and payload["kusdt_settlement"] is None:
            raise ReceiptInvalid("kusdt_settlement must be a JSON object, not null")
        if "payment_kind" in payload:
            if payload["payment_kind"] != PAYMENT_KIND_CHANNEL:
                raise ReceiptInvalid("payment_kind must be 'channel' when present")
            if "txid" in payload:
                raise ReceiptInvalid("channel receipt must not include txid")
            return ChannelDeliveryReceipt.model_validate(payload)
        return DeliveryReceipt.model_validate(payload)
    except ReceiptInvalid:
        raise
    except Exception as exc:
        raise ReceiptInvalid(f"receipt cannot be decoded: {exc}") from exc


def _resolve_pubkey(
    receipt: DeliveryReceipt | ChannelDeliveryReceipt,
    gateway_pubkey: str | ReceiptSigningPubkey | Sequence[Any],
) -> bytes:
    if isinstance(gateway_pubkey, str):
        key = gateway_pubkey.strip().lower()
        if HEX32_RE.fullmatch(key) is None:
            raise ReceiptInvalid("gateway_pubkey must be 32-byte lowercase hex")
        return bytes.fromhex(key)
    if isinstance(gateway_pubkey, ReceiptSigningPubkey):
        entries = [gateway_pubkey]
    elif isinstance(gateway_pubkey, Sequence) and not isinstance(gateway_pubkey, (bytes, bytearray, str)):
        try:
            entries = [
                item if isinstance(item, ReceiptSigningPubkey) else ReceiptSigningPubkey.model_validate(item)
                for item in gateway_pubkey
            ]
        except Exception as exc:
            raise ReceiptInvalid(f"receipt_signing_pubkeys cannot be decoded: {exc}") from exc
    else:
        raise ReceiptInvalid("gateway_pubkey must be a hex pubkey or receipt_signing_pubkeys")

    try:
        settled = datetime.fromisoformat(receipt.settled_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReceiptInvalid("settled_at is not RFC 3339") from exc
    for entry in entries:
        if entry.key_id != receipt.key_id:
            continue
        try:
            start = datetime.fromisoformat(entry.valid_from.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ReceiptInvalid("receipt signing key valid_from is not RFC 3339") from exc
        until: datetime | None = None
        if entry.valid_until is not None:
            try:
                until = datetime.fromisoformat(entry.valid_until.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ReceiptInvalid("receipt signing key valid_until is not RFC 3339") from exc
        if start <= settled and (until is None or settled < until):
            if HEX32_RE.fullmatch(entry.pubkey) is None:
                raise ReceiptInvalid("listed receipt signing pubkey is not 32-byte lowercase hex")
            return bytes.fromhex(entry.pubkey)
        raise ReceiptInvalid("receipt settled_at is outside the signing key validity window")
    raise ReceiptInvalid("receipt key_id is not in receipt_signing_pubkeys")


def _check_expected_channel(
    receipt: ChannelDeliveryReceipt,
    channel_id: str | None,
    sequence: int | None,
    settled_sompi: int | None,
) -> None:
    if channel_id is not None and receipt.channel_id != channel_id:
        raise ReceiptInvalid(
            f"channel_id {receipt.channel_id} does not match the voucher covenant_id {channel_id}"
        )
    if sequence is not None and receipt.sequence != sequence:
        raise ReceiptInvalid(
            f"sequence {receipt.sequence} does not match the voucher sequence {sequence}"
        )
    if settled_sompi is not None and receipt.settled_sompi != settled_sompi:
        raise ReceiptInvalid(
            f"settled_sompi {receipt.settled_sompi} does not match the voucher settled_sompi {settled_sompi}"
        )


def check_receipt_network(
    receipt: DeliveryReceipt | ChannelDeliveryReceipt,
    network: str,
    gateway_origin: str | None = None,
) -> None:
    """Raise `ReceiptInvalid` unless the receipt is bound to `network` (and `gateway_origin`, when pinned)."""
    if network not in RECEIPT_NETWORKS:
        raise ReceiptInvalid(f"unsupported verifier network {network!r}")
    if receipt.scheme not in RECEIPT_TAGS:
        raise ReceiptInvalid(f"scheme must be {SCHEME} or {SCHEME_V2}")
    if receipt.receipt_network != network:
        if receipt.scheme == SCHEME:
            raise ReceiptInvalid(
                f"kasgate-receipt-v1 has no network binding and is valid on {V1_RECEIPT_NETWORK} only, not {network}"
            )
        raise ReceiptInvalid(
            f"receipt network {receipt.receipt_network} differs from the expected network {network}"
        )
    if (
        gateway_origin is not None
        and receipt.scheme == SCHEME_V2
        and receipt.gateway_origin != gateway_origin
    ):
        raise ReceiptInvalid(
            f"receipt gateway_origin {receipt.gateway_origin!r} differs from {gateway_origin!r}"
        )


def receipt_body_of(response: httpx.Response) -> bytes:
    """The exact body bytes a receipt's `response_sha256` covers.

    For a Private 402 call (kasgate-private-402-v1) that is the response envelope as received, before decryption:
    the envelope kept on a response decrypted by the SDK, or the body of any response carrying
    `X-KasGate-Encrypted: 1`. Otherwise it is the response body. Existing receipts are byte-compatible.
    """
    from .private402 import PRIVATE_EXTENSION, PrivateCallInfo

    info = response.extensions.get(PRIVATE_EXTENSION)
    if isinstance(info, PrivateCallInfo):
        return info.response_envelope
    return response.content


def verify_receipt(
    receipt: Any,
    raw_body: bytes | bytearray | httpx.Response,
    gateway_pubkey: str | ReceiptSigningPubkey | Sequence[Any],
    *,
    channel_id: str | None = None,
    sequence: int | None = None,
    settled_sompi: int | None = None,
    request_method: str | None = None,
    request_target: str | None = None,
    request_body: bytes | bytearray | None = None,
    network: str = V1_RECEIPT_NETWORK,
    gateway_origin: str | None = None,
) -> DeliveryReceipt | ChannelDeliveryReceipt:
    """Stateless kasgate-receipt-v1 / -v2 check: scheme, network binding, body SHA-256, JCS, tagged hash, BIP-340.

    `network` is the network the caller expects (default `kaspa:testnet-10`; pass `kaspa:mainnet` on mainnet).
    A v2 receipt must carry exactly that `network`; a v1 receipt (no network field) is accepted only for
    `kaspa:testnet-10`, so a testnet receipt can never be replayed as a mainnet one. With `gateway_origin` set,
    a v2 receipt must carry exactly that origin (v1 receipts predate origin binding).

    `gateway_pubkey` is a 32-byte lowercase hex x-only pubkey, or the published
    `receipt_signing_pubkeys` list (a `key_id` entry is accepted when
    valid_from <= settled_at < valid_until, or valid_until is null).

    A channel-paid receipt (`payment_kind="channel"`) is verified against
    `CHANNEL_CANONICAL_FIELDS` (no `txid`). `channel_id`, `sequence` and
    `settled_sompi` are required whenever `payment_kind` is present, and must
    equal the voucher just sent. `request_method`, `request_target` and
    `request_body` are also required: the receipt's `request_sha256` must equal
    the CONTRACTS fingerprint of the request the caller sent (the target is
    normalized like the gateway: a trailing empty ``?`` is dropped). On-chain and
    prepaid verification is unchanged and does not bind the live request.

    `raw_body` may be the `httpx.Response` itself: for a Private 402 call the response envelope bytes as received
    are hashed (see `receipt_body_of`). For a private channel call pass the request envelope bytes
    (`private_call_of(response).request_envelope`) as `request_body`.
    """
    parsed = parse_delivery_receipt(receipt)
    check_receipt_network(parsed, network, gateway_origin)
    expected = channel_id is not None or sequence is not None or settled_sompi is not None
    if expected and not isinstance(parsed, ChannelDeliveryReceipt):
        raise ReceiptInvalid("expected a channel-paid receipt")
    if isinstance(parsed, ChannelDeliveryReceipt):
        if channel_id is None or sequence is None or settled_sompi is None:
            raise ReceiptInvalid(
                "channel-paid receipt requires channel_id, sequence and settled_sompi"
            )
        if request_method is None or request_target is None or request_body is None:
            raise ReceiptInvalid(
                "channel-paid receipt requires request_method, request_target and request_body"
            )
        if not isinstance(request_body, (bytes, bytearray)):
            raise ReceiptInvalid("request_body must be bytes")
        expected_request = request_sha256(request_method, request_target, bytes(request_body))
        if parsed.request_sha256 != expected_request:
            raise ReceiptInvalid(
                f"request_sha256 {parsed.request_sha256} does not match the SHA-256 of the request "
                f"{expected_request}"
            )
        _check_expected_channel(parsed, channel_id, sequence, settled_sompi)
    if isinstance(raw_body, httpx.Response):
        raw_body = receipt_body_of(raw_body)
    if not isinstance(raw_body, (bytes, bytearray)):
        raise ReceiptInvalid("raw_body must be bytes")
    body = bytes(raw_body)
    digest = hashlib.sha256(body).hexdigest()
    if digest != parsed.response_sha256:
        raise ReceiptInvalid(
            f"response_sha256 {parsed.response_sha256} does not match SHA-256 of the raw body {digest}"
        )
    if parsed.response_bytes is not None and parsed.response_bytes != len(body):
        raise ReceiptInvalid(
            f"response_bytes {parsed.response_bytes} does not match the raw body length {len(body)}"
        )
    try:
        pubkey = _resolve_pubkey(parsed, gateway_pubkey)
        signature = bytes.fromhex(parsed.gateway_signature)
    except ReceiptInvalid:
        raise
    except Exception as exc:
        raise ReceiptInvalid(f"receipt signature cannot be decoded: {exc}") from exc
    prehash = tagged_hash(RECEIPT_TAGS[parsed.scheme], jcs_dumps(parsed.canonical_dict()))
    if not schnorr_verify(pubkey, prehash, signature):
        raise ReceiptInvalid("gateway_signature is not a valid BIP-340 signature over the receipt")
    return parsed

def parse_x_kasgate_receipt_header(raw: str | None) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
    """Decode one `X-KasGate-Receipt` header or trailer value, or return None if it is absent."""
    if not raw:
        return None
    try:
        from .protocol import decode_header_bytes

        return parse_delivery_receipt(decode_header_bytes(raw))
    except ReceiptInvalid:
        raise
    except Exception as exc:
        raise ReceiptInvalid(f"X-KasGate-Receipt cannot be decoded: {exc}") from exc


def pick_header_or_trailer_receipt(
    header: DeliveryReceipt | ChannelDeliveryReceipt | None,
    trailer: DeliveryReceipt | ChannelDeliveryReceipt | None,
) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
    """Use the header or trailer receipt. If both are present and differ, reject."""
    if header is not None and trailer is not None:
        if header != trailer:
            raise ReceiptInvalid("X-KasGate-Receipt header and trailer disagree")
        return header
    return header if header is not None else trailer
