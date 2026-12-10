"""X-KasGate-Response-Hash on paid, prepaid and metered settlement receipts."""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest

from kasgate_client import (
    PaymentResponse,
    ResponseHashMismatchError,
    prepaid_receipt_of,
    receipt_of,
)
from conftest import FakeGateway
from test_prepaid import PrepaidGateway


@pytest.fixture
def pgw() -> PrepaidGateway:
    return PrepaidGateway()

BODY = b'{"ok": true}'
DIGEST = hashlib.sha256(BODY).hexdigest()
WRONG = "ab" * 32
MALFORMED = "NOT-A-HASH"


def _payment_response(parsed: dict[str, Any]) -> str:
    return PaymentResponse(
        txId=parsed["signature"].txId,
        network="kaspa:testnet-10",
        usdValueAtSettlement="1.23456789",
    ).to_header()


def _paid_handler(header: str | None, body: bytes = BODY):
    def handler(_request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        headers = {"PAYMENT-RESPONSE": _payment_response(parsed)}
        if header is not None:
            headers["X-KasGate-Response-Hash"] = header
        return httpx.Response(200, headers=headers, content=body)

    return handler


def _with_prepaid_hash(
    pgw: PrepaidGateway, header: str | None, *, metered: bool = False
) -> None:
    original = pgw.call

    def call(request: httpx.Request) -> httpx.Response:
        response = original(request)
        raw = response.headers.get("X-KasGate-Prepaid-Receipt")
        if raw is None:
            return response
        headers = httpx.Headers(response.headers)
        if metered:
            from kasgate_client.prepaid import PrepaidReceipt

            receipt = PrepaidReceipt.from_header(raw)
            headers["X-KasGate-Prepaid-Receipt"] = receipt.model_copy(
                update={
                    "chargedSompi": receipt.amountSompi,
                    "units": 3,
                    "unit": "words",
                }
            ).to_header()
        if header is not None:
            headers["X-KasGate-Response-Hash"] = header
        return httpx.Response(response.status_code, headers=headers, content=response.content)

    pgw.call = call  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_paid_match(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(DIGEST)
    response = await make_client(gateway, use_free_trials=False).get("/p/demo")
    receipt = receipt_of(response)
    assert receipt is not None
    assert receipt.response_sha256 == DIGEST
    assert receipt.response_hash_header == DIGEST
    assert receipt.response_hash_match is True


@pytest.mark.asyncio
async def test_paid_mismatch_without_verify_is_reported(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(WRONG)
    response = await make_client(gateway, use_free_trials=False).get("/p/demo")
    receipt = receipt_of(response)
    assert receipt is not None
    assert receipt.response_sha256 == DIGEST
    assert receipt.response_hash_header == WRONG
    assert receipt.response_hash_match is False


@pytest.mark.asyncio
async def test_paid_mismatch_with_verify_raises(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(WRONG)
    client = make_client(gateway, use_free_trials=False, verify_response_hash=True)
    with pytest.raises(ResponseHashMismatchError) as caught:
        await client.get("/p/demo")
    assert caught.value.response_sha256 == DIGEST
    assert caught.value.response_hash_header == WRONG
    assert caught.value.settled is True  # the paid response carried PAYMENT-RESPONSE
    assert ResponseHashMismatchError(DIGEST, WRONG).settled is False
    assert ResponseHashMismatchError(DIGEST, WRONG, settled=True).settled is True


@pytest.mark.asyncio
async def test_paid_malformed_header_with_verify_raises(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(MALFORMED)
    client = make_client(gateway, use_free_trials=False, verify_response_hash=True)
    with pytest.raises(ResponseHashMismatchError) as caught:
        await client.get("/p/demo")
    assert caught.value.response_hash_header == MALFORMED


@pytest.mark.asyncio
async def test_paid_header_absent(make_client) -> None:
    gateway = FakeGateway()
    gateway.paid_handler = _paid_handler(None)
    response = await make_client(gateway, use_free_trials=False, verify_response_hash=True).get(
        "/p/demo"
    )
    receipt = receipt_of(response)
    assert receipt is not None
    assert receipt.response_sha256 == DIGEST
    assert receipt.response_hash_header is None
    assert receipt.response_hash_match is None


@pytest.mark.asyncio
async def test_prepaid_match(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    _with_prepaid_hash(pgw, None)
    # Hash after we know the body the gateway emits; wrap adds the matching header.
    first = pgw.call

    def call(request: httpx.Request) -> httpx.Response:
        response = first(request)
        digest = hashlib.sha256(response.content).hexdigest()
        headers = httpx.Headers(response.headers)
        if response.headers.get("X-KasGate-Prepaid-Receipt") is not None:
            headers["X-KasGate-Response-Hash"] = digest
        return httpx.Response(response.status_code, headers=headers, content=response.content)

    pgw.call = call  # type: ignore[method-assign]
    response = await make_client(pgw, use_free_trials=False).prepaid_request(
        "GET", "http://gateway.test/p/weather"
    )
    receipt = prepaid_receipt_of(response)
    assert receipt is not None
    digest = hashlib.sha256(response.content).hexdigest()
    assert receipt.response_sha256 == digest
    assert receipt.response_hash_header == digest
    assert receipt.response_hash_match is True


@pytest.mark.asyncio
async def test_prepaid_mismatch_without_verify_is_reported(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    _with_prepaid_hash(pgw, WRONG)
    response = await make_client(pgw, use_free_trials=False).prepaid_request(
        "GET", "http://gateway.test/p/weather"
    )
    receipt = prepaid_receipt_of(response)
    assert receipt is not None
    assert receipt.response_sha256 == hashlib.sha256(response.content).hexdigest()
    assert receipt.response_hash_header == WRONG
    assert receipt.response_hash_match is False


@pytest.mark.asyncio
async def test_prepaid_mismatch_with_verify_raises(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    _with_prepaid_hash(pgw, WRONG)
    client = make_client(pgw, use_free_trials=False, verify_response_hash=True)
    with pytest.raises(ResponseHashMismatchError) as caught:
        await client.prepaid_request("GET", "http://gateway.test/p/weather")
    assert caught.value.response_hash_header == WRONG


@pytest.mark.asyncio
async def test_prepaid_header_absent(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    response = await make_client(pgw, use_free_trials=False, verify_response_hash=True).prepaid_request(
        "GET", "http://gateway.test/p/weather"
    )
    receipt = prepaid_receipt_of(response)
    assert receipt is not None
    assert receipt.response_sha256 == hashlib.sha256(response.content).hexdigest()
    assert receipt.response_hash_header is None
    assert receipt.response_hash_match is None


@pytest.mark.asyncio
async def test_metered_prepaid_match(pgw: PrepaidGateway, make_client) -> None:
    pgw.balance = pgw.price
    original = pgw.call

    def call(request: httpx.Request) -> httpx.Response:
        response = original(request)
        raw = response.headers.get("X-KasGate-Prepaid-Receipt")
        if raw is None:
            return response
        from kasgate_client.prepaid import PrepaidReceipt

        receipt = PrepaidReceipt.from_header(raw)
        headers = httpx.Headers(response.headers)
        headers["X-KasGate-Prepaid-Receipt"] = receipt.model_copy(
            update={"chargedSompi": receipt.amountSompi, "units": 3, "unit": "words"}
        ).to_header()
        digest = hashlib.sha256(response.content).hexdigest()
        headers["X-KasGate-Response-Hash"] = digest
        return httpx.Response(response.status_code, headers=headers, content=response.content)

    pgw.call = call  # type: ignore[method-assign]
    response = await make_client(pgw, use_free_trials=False).prepaid_request(
        "GET", "http://gateway.test/p/weather"
    )
    receipt = prepaid_receipt_of(response)
    assert receipt is not None
    assert receipt.chargedSompi == str(pgw.price)
    assert receipt.units == 3 and receipt.unit == "words"
    digest = hashlib.sha256(response.content).hexdigest()
    assert receipt.response_sha256 == digest
    assert receipt.response_hash_header == digest
    assert receipt.response_hash_match is True
