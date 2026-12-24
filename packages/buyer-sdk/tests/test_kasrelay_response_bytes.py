"""Gateway-signed KasRelay receipts carry response_bytes: the buyer SDK must keep it in the signed JCS body."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from kasgate_client import ReceiptInvalid, verify_receipt
from kasgate_client.receipt import parse_delivery_receipt

VECTORS: dict[str, Any] = json.loads(
    (Path(__file__).parent / "vectors" / "kasrelay_response_bytes.json").read_text(encoding="utf-8")
)
BODY = base64.b64decode(VECTORS["body_b64"])
PUBKEY = VECTORS["pubkey"]
CHANNEL_BIND: dict[str, Any] = {
    "channel_id": "44" * 32,
    "sequence": 1,
    "settled_sompi": 50_000_000,
    "request_method": "GET",
    "request_target": "/p/kr-node",
    "request_body": b"",
}


def _receipt(name: str) -> dict[str, Any]:
    return dict(VECTORS["receipts"][name])


def _verify(receipt: dict[str, Any], body: bytes = BODY) -> Any:
    bind = CHANNEL_BIND if receipt.get("payment_kind") == "channel" else {}
    return verify_receipt(receipt, body, PUBKEY, **bind)


@pytest.mark.parametrize("name", ["onchain_v1", "onchain_v2", "channel_v1", "channel_v2"])
def test_gateway_signed_kasrelay_receipt_with_response_bytes_verifies(name: str) -> None:
    receipt = _receipt(name)
    assert receipt["response_bytes"] == len(BODY)
    parsed = parse_delivery_receipt(receipt)
    assert parsed.response_bytes == len(BODY)
    assert parsed.canonical_dict()["response_bytes"] == len(BODY)
    assert _verify(receipt).response_bytes == len(BODY)


@pytest.mark.parametrize("name", ["onchain_v1_no_bytes", "onchain_v2_no_bytes"])
def test_receipt_without_response_bytes_is_unchanged(name: str) -> None:
    receipt = _receipt(name)
    parsed = parse_delivery_receipt(receipt)
    assert parsed.response_bytes is None
    assert "response_bytes" not in parsed.canonical_dict()
    assert _verify(receipt).response_bytes is None


@pytest.mark.parametrize("name", ["onchain_v1", "onchain_v2", "channel_v1", "channel_v2"])
def test_one_byte_body_tamper_is_rejected(name: str) -> None:
    tampered = bytearray(BODY)
    tampered[0] ^= 0x01
    with pytest.raises(ReceiptInvalid, match="response_sha256"):
        _verify(_receipt(name), bytes(tampered))


@pytest.mark.parametrize("name", ["onchain_v1", "channel_v2"])
def test_tampered_response_bytes_is_rejected(name: str) -> None:
    receipt = _receipt(name)
    receipt["response_bytes"] = len(BODY) + 1
    with pytest.raises(ReceiptInvalid, match="response_bytes"):
        _verify(receipt)


@pytest.mark.parametrize("name", ["onchain_v2", "channel_v1"])
def test_stripped_response_bytes_breaks_the_signature(name: str) -> None:
    receipt = _receipt(name)
    del receipt["response_bytes"]
    with pytest.raises(ReceiptInvalid, match="gateway_signature"):
        _verify(receipt)


def test_appended_body_byte_fails_even_when_hash_is_checked_first() -> None:
    with pytest.raises(ReceiptInvalid):
        _verify(_receipt("onchain_v1"), BODY + b" ")


@pytest.mark.parametrize("bad", [True, False, -1, "43", 1.5])
@pytest.mark.parametrize("name", ["onchain_v1", "channel_v1"])
def test_malformed_response_bytes_is_rejected(name: str, bad: Any) -> None:
    receipt = _receipt(name)
    receipt["response_bytes"] = bad
    with pytest.raises(ReceiptInvalid):
        parse_delivery_receipt(receipt)


def test_zero_response_bytes_is_accepted_by_the_parser() -> None:
    receipt = _receipt("onchain_v1")
    receipt["response_bytes"] = 0
    assert parse_delivery_receipt(receipt).response_bytes == 0
