"""Tri-state settlement flag (True settled, None maybe, False not): what budget callers key on.

A reservation is committed whenever the payment may have been spent, because undercounting a spend cap is the
unsafe direction. The SDK quarantines the signed tx in every case below that is None.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from app import schemas as gw
from conftest import FLOOR, PRICE, FakeGateway
from test_prepaid import DEPOSIT, PrepaidGateway

import kasgate_client as sdk
from kasgate_client import settlement_of


def _paid(handler: Any) -> FakeGateway:
    gateway = FakeGateway()
    gateway.paid_handler = handler
    return gateway


def _receipt_header(parsed: dict[str, Any], tx_id: str | None = None) -> str:
    return sdk.PaymentResponse(
        txId=tx_id or parsed["signature"].txId, network="kaspa:testnet-10", usdValueAtSettlement="1.00000000"
    ).to_header()


class ReceiptsGateway(FakeGateway):
    """FakeGateway whose GET /v1/receipts/{txid} fallback answers with the given response."""

    def __init__(self, lookup: httpx.Response) -> None:
        super().__init__()
        self.lookup = lookup

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/receipts/"):
            return self.lookup
        return super().__call__(request)


# ------------------------------------------------------------------ outcomes the SDK quarantines without a receipt


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(409, json={"error": "payment_replayed", "message": "used"}), sdk.PaymentReplayedError),
        (httpx.Response(503, json={"error": "service_unavailable", "message": "down"}), sdk.PaymentRejectedError),
        (httpx.Response(402, json={"error": "tx_rejected", "message": "no"}), sdk.PaymentRejectedError),
        (httpx.Response(200, json={"ok": True}), sdk.PaymentReceiptError),
    ],
    ids=["409-replayed", "503-no-receipt", "tx-rejected", "2xx-no-payment-response"],
)
async def test_quarantined_outcomes_without_a_receipt_are_maybe_settled(
    make_client, response: httpx.Response, error: type[Exception]
) -> None:
    client = make_client(_paid(lambda request, parsed: response))
    with pytest.raises(error) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is None  # type: ignore[attr-defined]
    assert settlement_of(caught.value) is None


async def test_payment_expired_without_a_receipt_is_not_settled(make_client) -> None:
    client = make_client(
        _paid(lambda request, parsed: httpx.Response(402, json={"error": "payment_expired", "message": "gone"}))
    )
    with pytest.raises(sdk.PaymentExpiredError) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is False
    assert settlement_of(caught.value) is False


@pytest.mark.parametrize("header", ["PAYMENT-RESPONSE", "X-KasGate-Receipt"])
async def test_a_receipt_header_makes_the_error_settled(make_client, header: str) -> None:
    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        value = _receipt_header(parsed) if header == "PAYMENT-RESPONSE" else "opaque"
        return httpx.Response(402, headers={header: value}, json={"error": "payment_expired", "message": "m"})

    client = make_client(_paid(handler))
    with pytest.raises(sdk.PaymentRejectedError) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is True and settlement_of(caught.value) is True


async def test_status_unknown_after_a_signed_transport_failure_is_maybe_settled(make_client) -> None:
    def boom(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        raise httpx.ReadError("reset")

    client = make_client(_paid(boom))
    with pytest.raises(sdk.PaymentStatusUnknownError) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is None and settlement_of(caught.value) is None


# ------------------------------------------------------------------ verify_receipt failures happen after settlement


async def test_receipt_missing_after_an_accepted_payment_is_settled(make_client) -> None:
    gateway = ReceiptsGateway(httpx.Response(404, json={"error": "not_found", "message": "no"}))
    gateway.paid_handler = lambda request, parsed: httpx.Response(
        200, headers={"PAYMENT-RESPONSE": _receipt_header(parsed)}, json={"ok": True}
    )
    client = make_client(gateway, verify_receipt=True, receipt_signing_pubkey="ab" * 32)
    with pytest.raises(sdk.ReceiptMissing) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is True and settlement_of(caught.value) is True


@pytest.mark.parametrize("via", ["bad-header", "lookup-failure"])
async def test_receipt_invalid_after_an_accepted_payment_is_settled(make_client, via: str) -> None:
    gateway = ReceiptsGateway(httpx.Response(500, json={"error": "boom", "message": "no"}))

    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        headers = {"PAYMENT-RESPONSE": _receipt_header(parsed)}
        if via == "bad-header":
            headers["X-KasGate-Receipt"] = "not-a-receipt"
        return httpx.Response(200, headers=headers, json={"ok": True})

    gateway.paid_handler = handler
    client = make_client(gateway, verify_receipt=True, receipt_signing_pubkey="ab" * 32)
    with pytest.raises(sdk.ReceiptInvalid) as caught:
        await client.get("/p/demo")
    assert caught.value.settled is True and settlement_of(caught.value) is True


def test_a_receipt_verified_on_its_own_is_not_a_payment_outcome() -> None:
    assert sdk.ReceiptInvalid("x").settled is False and settlement_of(sdk.ReceiptInvalid("x")) is False
    assert sdk.ReceiptMissing("x").settled is False


# ------------------------------------------------------------------ errors the SDK does not wrap


async def test_unwrapped_httpx_error_after_a_signed_send_is_marked_as_maybe_settled(make_client) -> None:
    def boom(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        raise httpx.DecodingError("bad gzip")  # not in _SIGNED_REQUEST_AMBIGUOUS

    client = make_client(_paid(boom))
    with pytest.raises(httpx.DecodingError) as caught:
        await client.get("/p/demo")
    assert settlement_of(caught.value) is None


async def test_cancellation_after_signing_is_marked_and_before_signing_is_not(make_client) -> None:
    def cancelled(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        raise asyncio.CancelledError

    client = make_client(_paid(cancelled))
    with pytest.raises(asyncio.CancelledError) as caught:
        await client.get("/p/demo")
    assert settlement_of(caught.value) is None

    class UnsignedCancel(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            raise asyncio.CancelledError

    early = make_client(UnsignedCancel())
    with pytest.raises(asyncio.CancelledError) as before:
        await early.get("/p/demo")
    assert settlement_of(before.value) is False


async def test_cancellation_during_the_receipt_lookup_is_marked(make_client) -> None:
    class CancelOnLookup(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/v1/receipts/"):
                raise asyncio.CancelledError
            return super().__call__(request)

    gateway = CancelOnLookup()
    gateway.paid_handler = lambda request, parsed: httpx.Response(
        200, headers={"PAYMENT-RESPONSE": _receipt_header(parsed)}, json={"ok": True}
    )
    client = make_client(gateway, verify_receipt=True, receipt_signing_pubkey="ab" * 32)
    with pytest.raises(asyncio.CancelledError) as caught:
        await client.get("/p/demo")
    assert settlement_of(caught.value) is None


# ------------------------------------------------------------------ prepaid deposits


@pytest.mark.parametrize(
    ("response", "error", "settled"),
    [
        (httpx.Response(409, json={"error": "payment_replayed", "message": "used"}), sdk.PaymentReplayedError, None),
        (httpx.Response(500, json={"error": "boom", "message": "no"}), sdk.PaymentRejectedError, None),
        (httpx.Response(503, json={"error": "tx_rejected", "message": "no"}), sdk.PaymentRejectedError, None),
        (httpx.Response(402, json={"error": "tx_rejected", "message": "no"}), sdk.PaymentRejectedError, None),
        (httpx.Response(402, json={"error": "payment_expired", "message": "gone"}), sdk.PaymentExpiredError, False),
        (httpx.Response(201, json={"ok": True}), sdk.PaymentReceiptError, None),
    ],
    ids=["409", "5xx", "503-tx-rejected", "402-tx-rejected", "payment-expired", "201-no-payment-response"],
)
async def test_deposit_outcomes_carry_the_tri_state_flag(
    make_client, monkeypatch, response: httpx.Response, error: type[Exception], settled: bool | None
) -> None:
    pgw = PrepaidGateway()
    monkeypatch.setattr(pgw, "deposit", lambda request: response)
    client = make_client(pgw)
    with pytest.raises(error) as caught:
        await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
    assert caught.value.settled is settled  # type: ignore[attr-defined]
    assert settlement_of(caught.value) is settled


async def test_deposit_transport_failure_after_signing_is_maybe_settled(make_client, monkeypatch) -> None:
    pgw = PrepaidGateway()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset")

    monkeypatch.setattr(pgw, "deposit", boom)
    client = make_client(pgw)
    with pytest.raises(sdk.PaymentStatusUnknownError) as caught:
        await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
    assert settlement_of(caught.value) is None


async def test_deposit_cancellation_after_signing_is_marked(make_client, monkeypatch) -> None:
    pgw = PrepaidGateway()

    def cancelled(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    monkeypatch.setattr(pgw, "deposit", cancelled)
    client = make_client(pgw)
    with pytest.raises(asyncio.CancelledError) as caught:
        await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
    assert settlement_of(caught.value) is None


# ------------------------------------------------------------------ post-payment steps, quarantined non-2xx, prepaid receipt


MERCHANT_SHARE = PRICE - max(-(-PRICE * 150 // 10_000), FLOOR)


def _credit_header(tx_id: str) -> str:
    return gw.FailedDeliveryCreditReceipt(
        creditId=uuid.uuid4(),
        kind="failed_delivery_credit",
        txId=tx_id,
        merchantId=uuid.uuid4(),
        creditSompi=str(MERCHANT_SHARE),
        balanceSompi=str(MERCHANT_SHARE),
        reason="attempts_exhausted",
    ).to_header()


def _credited_502(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
    headers = {"PAYMENT-RESPONSE": _receipt_header(parsed), "X-KasGate-Credit": _credit_header(parsed["signature"].txId)}
    return httpx.Response(502, headers=headers, json={"error": "upstream_error", "message": "down"})


@pytest.mark.parametrize("failure", [asyncio.CancelledError(), httpx.ReadError("reset")], ids=["cancelled", "read-error"])
async def test_error_while_confirming_a_credit_after_a_paid_call_is_marked_in_flight(make_client, failure) -> None:
    client = make_client(_paid(_credited_502), auto_confirm_credit=True, max_redeliveries=0)

    async def confirm(*args: Any, **kwargs: Any) -> Any:
        raise failure

    client.confirm_credit = confirm  # type: ignore[method-assign]
    with pytest.raises(type(failure)) as caught:
        await client.get("/p/demo")
    assert settlement_of(caught.value) is None


async def test_error_while_observing_a_credit_on_an_unpaid_response_is_not_marked(make_client) -> None:
    class Free(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                502, headers={"X-KasGate-Credit": _credit_header("aa" * 32)}, json={"error": "x", "message": "m"}
            )

    client = make_client(Free(), auto_confirm_credit=True)

    async def confirm(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadError("reset")

    client.confirm_credit = confirm  # type: ignore[method-assign]
    with pytest.raises(httpx.ReadError) as caught:
        await client.get("/p/demo")
    assert settlement_of(caught.value) is False


async def test_non_2xx_without_a_receipt_after_a_signed_send_is_flagged_as_possibly_spent(make_client) -> None:
    client = make_client(_paid(lambda request, parsed: httpx.Response(400, json={"error": "bad", "message": "m"})))
    response = await client.get("/p/demo")
    assert response.status_code == 400
    assert sdk.payment_in_flight_of(response) is True


async def test_settled_and_successful_responses_are_not_flagged(make_client) -> None:
    ok = await make_client(FakeGateway()).get("/p/demo")
    assert ok.status_code == 200 and sdk.payment_in_flight_of(ok) is False
    settled = _paid(
        lambda request, parsed: httpx.Response(
            400, headers={"PAYMENT-RESPONSE": _receipt_header(parsed)}, json={"error": "bad", "message": "m"}
        )
    )
    response = await make_client(settled).get("/p/demo")
    assert response.status_code == 400 and sdk.payment_in_flight_of(response) is False


async def test_prepaid_receipt_on_a_402_after_a_paid_send_is_settled_and_never_repays(make_client) -> None:
    gateway = _paid(
        lambda request, parsed: httpx.Response(
            402, headers={"X-KasGate-Prepaid-Receipt": "opaque"}, json={"error": "payment_expired", "message": "m"}
        )
    )
    client = make_client(gateway)
    with pytest.raises(sdk.PaymentRejectedError) as caught:
        await client.get("/p/demo")
    assert not isinstance(caught.value, sdk.PaymentExpiredError)
    assert caught.value.settled is True and settlement_of(caught.value) is True
    assert len(gateway.signatures) == 1  # no re-challenge, no second payment
