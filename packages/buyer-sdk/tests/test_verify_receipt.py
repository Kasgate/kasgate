"""Offline kasgate-receipt-v1 tests, following the locked vectors and cases."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from kasgate_client import ReceiptInvalid, ReceiptMissing, PaymentResponse, receipt_of, verify_receipt
from kasgate_client.prepaid import PrepaidReceipt
from kasgate_client.protocol import encode_header
from kasgate_client.receipt import DeliveryReceipt
from conftest import FakeGateway
from test_prepaid import PrepaidGateway

FIXTURE_DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "kasgate-receipt-v1"
BODY = (FIXTURE_DIR / "body").read_bytes()
RECEIPT = json.loads((FIXTURE_DIR / "receipt.json").read_text())
PUBKEY = json.loads((FIXTURE_DIR / "keypair.json").read_text())["pubkey"]
WRONG_KEY = "11" * 32
PARSED_RECEIPT = DeliveryReceipt.model_validate(RECEIPT)


def _payment_response(parsed: dict, receipt=None) -> str:
    extensions = None if receipt is None else {"kasgate": {"receipt": receipt}}
    return PaymentResponse(
        txId=parsed["signature"].txId,
        network="kaspa:testnet-10",
        usdValueAtSettlement="1.23456789",
        extensions=extensions,
    ).to_header()


def _paid_handler(*, receipt=None, trailer=None, body: bytes = BODY, status: int = 200):
    def handler(_request: httpx.Request, parsed: dict) -> httpx.Response:
        headers = {"PAYMENT-RESPONSE": _payment_response(parsed, receipt)}
        response = httpx.Response(status, headers=headers, content=body)
        if trailer is not None:
            response.extensions["http_trailers"] = httpx.Headers(
                {"X-KasGate-Receipt": encode_header(PARSED_RECEIPT if trailer is RECEIPT else DeliveryReceipt.model_validate(trailer))}
            )
        return response

    return handler


class LookupGateway(FakeGateway):
    lookup_status: int = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/receipts/"):
            self.requests.append(request)
            if self.lookup_status == 200:
                return httpx.Response(200, json=RECEIPT)
            return httpx.Response(self.lookup_status, json={"error": "not_found"})
        return super().__call__(request)


class RecordingGateway(LookupGateway):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[httpx.Response] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        self.seen.append(response)
        return response


@pytest.fixture
def pgw() -> PrepaidGateway:
    return PrepaidGateway()


def test_valid_fixture_verifies() -> None:
    parsed = verify_receipt(RECEIPT, BODY, PUBKEY)
    assert parsed.scheme == "kasgate-receipt-v1"
    assert parsed.key_id == PUBKEY
    assert parsed.response_status == 200


def test_flipped_body_byte_fails() -> None:
    flipped = bytes([BODY[0] ^ 1]) + BODY[1:]
    with pytest.raises(ReceiptInvalid, match="response_sha256"):
        verify_receipt(RECEIPT, flipped, PUBKEY)


def test_flipped_canonical_field_fails() -> None:
    for field, value in (("txid", "ab" * 32), ("response_status", 502)):
        tampered = dict(RECEIPT)
        tampered[field] = value
        with pytest.raises(ReceiptInvalid):
            verify_receipt(tampered, BODY, PUBKEY)


def test_signature_from_the_wrong_key_fails() -> None:
    with pytest.raises(ReceiptInvalid):
        verify_receipt(RECEIPT, BODY, WRONG_KEY)


def test_published_key_set_is_accepted() -> None:
    parsed = verify_receipt(
        RECEIPT,
        BODY,
        [
            {
                "key_id": PUBKEY,
                "pubkey": PUBKEY,
                "valid_from": "2026-01-01T00:00:00.000Z",
                "valid_until": None,
            }
        ],
    )
    assert parsed.key_id == PUBKEY


def test_retired_key_still_verifies_if_valid_at_settled_at() -> None:
    """valid_until is after settled_at but before now; the receipt must still verify."""
    parsed = verify_receipt(
        RECEIPT,
        BODY,
        [
            {
                "key_id": PUBKEY,
                "pubkey": PUBKEY,
                "valid_from": "2026-01-01T00:00:00.000Z",
                "valid_until": "2026-12-03T09:16:00.000Z",
            }
        ],
    )
    assert parsed.key_id == PUBKEY


def test_settled_at_outside_key_window_is_rejected() -> None:
    with pytest.raises(ReceiptInvalid, match="validity window"):
        verify_receipt(
            RECEIPT,
            BODY,
            [
                {
                    "key_id": PUBKEY,
                    "pubkey": PUBKEY,
                    "valid_from": "2026-01-01T00:00:00.000Z",
                    "valid_until": "2026-12-03T09:15:00.000Z",
                }
            ],
        )
    with pytest.raises(ReceiptInvalid, match="validity window"):
        verify_receipt(
            RECEIPT,
            BODY,
            [
                {
                    "key_id": PUBKEY,
                    "pubkey": PUBKEY,
                    "valid_from": "2026-12-03T09:15:00.001Z",
                    "valid_until": None,
                }
            ],
        )


@pytest.mark.asyncio
async def test_verify_receipt_from_payment_header(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(receipt=RECEIPT)
    response = await make_client(
        gateway,
        use_free_trials=False,
        verify_receipt=True,
        receipt_signing_pubkey=PUBKEY,
    ).get("/p/kas-price")
    assert receipt_of(response) is not None
    assert not any(request.url.path.startswith("/v1/receipts") for request in gateway.requests)


@pytest.mark.asyncio
async def test_verify_receipt_from_trailer(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(trailer=RECEIPT)
    response = await make_client(
        gateway,
        use_free_trials=False,
        verify_receipt=True,
        receipt_signing_pubkey=PUBKEY,
    ).get("/p/kas-price")
    assert receipt_of(response) is not None


@pytest.mark.asyncio
async def test_verify_receipt_lookup_fallback(make_client) -> None:
    gateway = LookupGateway()
    gateway.paid_handler = _paid_handler()
    response = await make_client(
        gateway,
        use_free_trials=False,
        verify_receipt=True,
        receipt_signing_pubkey=PUBKEY,
    ).get("/p/kas-price")
    assert receipt_of(response) is not None
    assert any(request.url.path.startswith("/v1/receipts/") for request in gateway.requests)


@pytest.mark.asyncio
async def test_verify_receipt_missing_after_lookup_raises(make_client) -> None:
    gateway = LookupGateway()
    gateway.lookup_status = 404
    gateway.paid_handler = _paid_handler()
    client = make_client(
        gateway, use_free_trials=False, verify_receipt=True, receipt_signing_pubkey=PUBKEY
    )
    with pytest.raises(ReceiptMissing):
        await client.get("/p/kas-price")


@pytest.mark.asyncio
async def test_402_has_no_receipt_and_no_response_hash(make_client) -> None:
    gateway = RecordingGateway()
    gateway.paid_handler = _paid_handler(receipt=RECEIPT)
    await make_client(
        gateway, use_free_trials=False, verify_receipt=True, receipt_signing_pubkey=PUBKEY
    ).get("/p/kas-price")
    quotes = [item for item in gateway.seen if item.status_code == 402]
    assert quotes
    for quote in quotes:
        assert quote.headers.get("PAYMENT-RESPONSE") is None
        assert quote.headers.get("X-KasGate-Response-Hash") is None
        assert quote.headers.get("X-KasGate-Receipt") is None


@pytest.mark.asyncio
async def test_prepaid_header_receipt_verifies(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    original = pgw.call

    def call(request: httpx.Request) -> httpx.Response:
        response = original(request)
        raw = response.headers.get("X-KasGate-Prepaid-Receipt")
        if raw is None:
            return response
        parsed = PrepaidReceipt.from_header(raw)
        headers = httpx.Headers(response.headers)
        headers["X-KasGate-Prepaid-Receipt"] = parsed.model_copy(
            update={"receipt": PARSED_RECEIPT}
        ).to_header()
        return httpx.Response(response.status_code, headers=headers, content=BODY)

    pgw.call = call  # type: ignore[method-assign]
    response = await make_client(
        pgw, use_free_trials=False, verify_receipt=True, receipt_signing_pubkey=PUBKEY
    ).prepaid_request("GET", "http://gateway.test/p/weather")
    assert response.content == BODY
