"""BIP-340 verification and tamper detection for kasgate-receipt-v2 kusdt_settlement blocks."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from kasgate_client import ReceiptInvalid
from kasgate_client.receipt import (
    MAINNET_KUSDT_COVENANT_ID,
    RECEIPT_TAG_V2,
    SCHEME_V2,
    DeliveryReceipt,
    jcs_dumps,
    request_sha256,
    tagged_hash,
    verify_receipt,
)

TN10_KUSDT_COVENANT_ID = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb"

_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def _point_add(a: tuple[int, int] | None, b: tuple[int, int] | None) -> tuple[int, int] | None:
    if a is None:
        return b
    if b is None:
        return a
    x1, y1 = a
    x2, y2 = b
    if x1 == x2 and y1 != y2:
        return None
    if a == b:
        lam = (3 * x1 * x1 * pow(2 * y1, _P - 2, _P)) % _P
    else:
        lam = ((y2 - y1) * pow((x2 - x1) % _P, _P - 2, _P)) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _point_mul(k: int, point: tuple[int, int] = _G) -> tuple[int, int]:
    res: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    while k:
        if k & 1:
            res = _point_add(res, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    assert res is not None
    return res


def _sign_bip340(secret_int: int, msg32: bytes) -> tuple[str, str]:
    pub = _point_mul(secret_int)
    d = secret_int if pub[1] % 2 == 0 else _N - secret_int
    pub_bytes = pub[0].to_bytes(32, "big")
    k0 = int.from_bytes(tagged_hash("BIP0340/nonce", d.to_bytes(32, "big") + pub_bytes + msg32), "big") % _N
    r_pt = _point_mul(k0)
    k = k0 if r_pt[1] % 2 == 0 else _N - k0
    r_bytes = r_pt[0].to_bytes(32, "big")
    e = int.from_bytes(tagged_hash("BIP0340/challenge", r_bytes + pub_bytes + msg32), "big") % _N
    s = (k + e * d) % _N
    return pub_bytes.hex(), (r_bytes + s.to_bytes(32, "big")).hex()


def _signed_kusdt_v2_receipt(body: bytes = b'{"ok":true}') -> tuple[dict[str, Any], str, bytes]:
    secret_int = 7
    pub_hex, _ = _sign_bip340(secret_int, b"\x00" * 32)
    txid = "021cc1bc5bbf94404a736e308c674426eb4e0db8ccc3baa9cbdc2f103552ef04"
    fields: dict[str, Any] = {
        "endpoint_slug": "pay/merchant-1",
        "gateway_origin": "https://gw-testnet.kasgate.app",
        "key_id": pub_hex,
        "kusdt_settlement": {
            "amount_units": 1_999_550,
            "covenant_id": TN10_KUSDT_COVENANT_ID,
            "decimals": 6,
            "network": "kaspa:testnet-10",
            "output_index": 0,
            "txid": txid,
        },
        "network": "kaspa:testnet-10",
        "request_sha256": request_sha256("POST", "/v1/pay/sessions", b""),
        "response_sha256": hashlib.sha256(body).hexdigest(),
        "response_status": 200,
        "scheme": SCHEME_V2,
        "settled_at": "2026-12-24T12:00:00.000Z",
        "txid": txid,
    }
    digest = tagged_hash(RECEIPT_TAG_V2, jcs_dumps(fields))
    _, sig_hex = _sign_bip340(secret_int, digest)
    return {**fields, "gateway_signature": sig_hex}, pub_hex, body


def test_kusdt_v2_receipt_verifies_end_to_end() -> None:
    receipt, pub_hex, body = _signed_kusdt_v2_receipt()
    verified = verify_receipt(
        receipt,
        body,
        pub_hex,
        request_method="POST",
        request_target="/v1/pay/sessions",
        request_body=b"",
        network="kaspa:testnet-10",
        gateway_origin="https://gw-testnet.kasgate.app",
    )
    assert isinstance(verified, DeliveryReceipt)
    assert verified.kusdt_settlement is not None
    assert verified.kusdt_settlement.covenant_id == TN10_KUSDT_COVENANT_ID
    assert verified.kusdt_settlement.amount_units == 1_999_550
    assert verified.kusdt_settlement.decimals == 6


@pytest.mark.parametrize(
    ("field", "tampered"),
    [
        ("covenant_id", "f" * 64),
        ("amount_units", 1_999_551),
        ("decimals", 8),
        ("output_index", 1),
        ("txid", "a" * 64),
        ("network", "kaspa:mainnet"),
    ],
)
def test_kusdt_v2_receipt_tamper_rejected(field: str, tampered: Any) -> None:
    receipt, pub_hex, body = _signed_kusdt_v2_receipt()
    bad = dict(receipt)
    bad["kusdt_settlement"] = {**receipt["kusdt_settlement"], field: tampered}
    with pytest.raises(ReceiptInvalid):
        verify_receipt(
            bad,
            body,
            pub_hex,
            request_method="POST",
            request_target="/v1/pay/sessions",
            request_body=b"",
            network="kaspa:testnet-10",
        )


def test_kusdt_receipt_rejects_mainnet_covenant_and_v1() -> None:
    receipt, pub_hex, body = _signed_kusdt_v2_receipt()
    bad_mainnet = dict(receipt)
    bad_mainnet["kusdt_settlement"] = {**receipt["kusdt_settlement"], "covenant_id": MAINNET_KUSDT_COVENANT_ID}
    with pytest.raises(ReceiptInvalid):
        verify_receipt(bad_mainnet, body, pub_hex, network="kaspa:testnet-10")

    bad_v1 = {k: v for k, v in receipt.items() if k not in ("network", "gateway_origin")}
    bad_v1["scheme"] = "kasgate-receipt-v1"
    with pytest.raises(ReceiptInvalid):
        verify_receipt(bad_v1, body, pub_hex, network="kaspa:testnet-10")


def test_kusdt_receipt_explicit_null_settlement_rejected() -> None:
    receipt, pub_hex, body = _signed_kusdt_v2_receipt()
    with_null = {**receipt, "kusdt_settlement": None}
    with pytest.raises(ReceiptInvalid, match="null"):
        verify_receipt(with_null, body, pub_hex, network="kaspa:testnet-10")

    # Absent kusdt_settlement stays valid on a plain v2 receipt (only an explicit null is rejected).
    fields = {k: v for k, v in receipt.items() if k not in ("gateway_signature", "kusdt_settlement")}
    digest = tagged_hash(RECEIPT_TAG_V2, jcs_dumps(fields))
    _, sig_hex = _sign_bip340(7, digest)
    plain = {**fields, "gateway_signature": sig_hex}
    verified = verify_receipt(plain, body, pub_hex, network="kaspa:testnet-10")
    assert isinstance(verified, DeliveryReceipt)
    assert verified.kusdt_settlement is None
