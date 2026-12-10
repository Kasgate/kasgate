"""Budget rule: a reservation is committed whenever the payment may have been spent, released only when it was not.

Undercounting the session spend cap is the unsafe direction, so every outcome where the SDK signed a payment and
quarantined the tx (settled, or maybe settled) commits, in call_with_budget and in prepaid_deposit. Cancellations after
signing commit as well and are re-raised unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import kasgate_client as sdk
import pytest
from mcp import Client
from sdk_helpers import PRICE, FakeGateway
from test_credit_tools import CreditWorld, make_world_server
from test_mcp_server import KAS, make_server, structured
from test_prepaid_tools import Gateway as PrepaidGateway
from test_prepaid_tools import make_server as make_prepaid_server

RECEIPT_KEY = "ab" * 32


def _receipt(parsed: dict[str, Any], tx_id: str | None = None) -> str:
    return sdk.PaymentResponse(
        txId=tx_id or parsed["signature"].txId, network="kaspa:testnet-10", usdValueAtSettlement="1.00000000"
    ).to_header()


class ReceiptsGateway(FakeGateway):
    def __init__(self, lookup: httpx.Response) -> None:
        super().__init__()
        self.lookup = lookup

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/receipts/"):
            return self.lookup
        return super().__call__(request)


async def _call_with_budget(fake: FakeGateway, **buyer_kwargs: Any) -> tuple[Any, dict[str, Any]]:
    server, _ = make_server(fake, session_budget_sompi=50 * KAS, **buyer_kwargs)
    async with Client(server) as client:
        result = await client.call_tool("call_with_budget", {"slug": "demo-abc123"})
        budget = structured(await client.call_tool("get_budget", {}))
    return result, budget


def _raising(exc: BaseException):
    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        raise exc

    return handler


# ------------------------------------------------------------------ call_with_budget


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(409, json={"error": "payment_replayed", "message": "used"}),
        httpx.Response(503, json={"error": "service_unavailable", "message": "down"}),
        httpx.Response(402, json={"error": "tx_rejected", "message": "no"}),
        httpx.Response(200, json={"ok": True}),
    ],
    ids=["409-payment-replayed", "503-no-receipt", "tx-rejected", "2xx-without-payment-response"],
)
async def test_call_with_budget_commits_when_the_sdk_quarantined_the_tx_without_a_receipt(
    response: httpx.Response,
) -> None:
    fake = FakeGateway()
    fake.paid_handler = lambda request, parsed: response
    result, budget = await _call_with_budget(fake)
    assert result.is_error
    assert "may have been sent" in result.content[0].text
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0
    assert len(fake.signatures) == 1


async def test_call_with_budget_releases_when_the_gateway_forgot_the_nonce() -> None:
    fake = FakeGateway()
    fake.paid_handler = lambda request, parsed: httpx.Response(
        402, json={"error": "payment_expired", "message": "gone"}
    )
    result, budget = await _call_with_budget(fake)
    assert result.is_error and "PaymentExpiredError" in result.content[0].text
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0


async def test_call_with_budget_commits_on_payment_status_unknown() -> None:
    fake = FakeGateway()
    fake.paid_handler = _raising(httpx.ReadError("connection reset"))
    result, budget = await _call_with_budget(fake)
    assert result.is_error and "PaymentStatusUnknownError" in result.content[0].text
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0
    assert len(fake.signatures) == 1


async def test_call_with_budget_commits_when_an_httpx_error_escapes_after_a_signed_send() -> None:
    fake = FakeGateway()
    fake.paid_handler = _raising(httpx.DecodingError("bad gzip"))  # not wrapped into PaymentStatusUnknownError
    result, budget = await _call_with_budget(fake)
    assert result.is_error and "gateway request failed: DecodingError" in result.content[0].text
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0


async def test_call_with_budget_releases_when_an_httpx_error_escapes_before_signing() -> None:
    class Down(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/p/"):
                raise httpx.ConnectError("refused")
            return super().__call__(request)

    result, budget = await _call_with_budget(Down())
    assert result.is_error
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0


@pytest.mark.parametrize("failure", ["missing", "invalid-header", "lookup-failure"])
async def test_call_with_budget_commits_when_verify_receipt_fails_after_settlement(failure: str) -> None:
    fake = ReceiptsGateway(
        httpx.Response(404, json={"error": "not_found", "message": "no"})
        if failure == "missing"
        else httpx.Response(500, json={"error": "boom", "message": "no"})
    )

    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        headers = {"PAYMENT-RESPONSE": _receipt(parsed)}
        if failure == "invalid-header":
            headers["X-KasGate-Receipt"] = "not-a-receipt"
        return httpx.Response(200, headers=headers, json={"ok": True})

    fake.paid_handler = handler
    result, budget = await _call_with_budget(fake, verify_receipt=True, receipt_signing_pubkey=RECEIPT_KEY)
    assert result.is_error
    text = result.content[0].text
    assert ("ReceiptMissing" if failure == "missing" else "ReceiptInvalid") in text
    assert "settled" in text
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0
    assert len(fake.signatures) == 1


async def _direct_budget(server: Any) -> dict[str, Any]:
    return structured(await server.call_tool("get_budget", {}))


async def test_call_with_budget_commits_on_a_cancellation_after_signing_and_reraises() -> None:
    fake = FakeGateway()
    fake.paid_handler = _raising(asyncio.CancelledError())
    server, _ = make_server(fake, session_budget_sompi=50 * KAS)
    with pytest.raises(asyncio.CancelledError):
        await server.call_tool("call_with_budget", {"slug": "demo-abc123"})
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0
    assert len(fake.signatures) == 1


async def test_call_with_budget_releases_on_a_cancellation_before_signing_and_reraises() -> None:
    class CancelFirst(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/p/"):
                raise asyncio.CancelledError
            return super().__call__(request)

    fake = CancelFirst()
    server, _ = make_server(fake, session_budget_sompi=50 * KAS)
    with pytest.raises(asyncio.CancelledError):
        await server.call_tool("call_with_budget", {"slug": "demo-abc123"})
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0
    assert fake.signatures == []


async def test_call_with_budget_commits_when_the_task_is_cancelled_while_the_signed_send_is_in_flight() -> None:
    entered = asyncio.Event()

    class Hang(FakeGateway):
        async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
            if request.headers.get("PAYMENT-SIGNATURE") is not None:
                entered.set()
                await asyncio.sleep(60)
            return super().__call__(request)

    fake = Hang()
    server, _ = make_server(fake, session_budget_sompi=50 * KAS)
    task = asyncio.ensure_future(server.call_tool("call_with_budget", {"slug": "demo-abc123"}))
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0


# ------------------------------------------------------------------ prepaid_deposit

DEPOSIT_KAS = "1"


class DepositGateway(PrepaidGateway):
    def __init__(self, deposit: Any) -> None:
        super().__init__()
        self.deposit = deposit

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/prepaid/deposits":
            return self.deposit(request)
        return super().__call__(request)


async def _deposit(deposit: Any) -> tuple[Any, dict[str, Any]]:
    server = make_prepaid_server(DepositGateway(deposit), session_budget_sompi=5 * KAS)
    async with Client(server) as client:
        result = await client.call_tool("prepaid_deposit", {"slug": "cheap-api", "amount_kas": DEPOSIT_KAS})
        budget = structured(await client.call_tool("get_budget", {}))
    return result, budget


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(409, json={"error": "payment_replayed", "message": "used"}),
        httpx.Response(500, json={"error": "boom", "message": "no"}),
        httpx.Response(503, json={"error": "tx_rejected", "message": "no"}),
        httpx.Response(402, json={"error": "tx_rejected", "message": "no"}),
        httpx.Response(201, json={"ok": True}),
    ],
    ids=["409", "5xx", "503", "402-tx-rejected", "201-without-payment-response"],
)
async def test_prepaid_deposit_commits_when_the_sdk_quarantined_the_tx_without_a_receipt(
    response: httpx.Response,
) -> None:
    result, budget = await _deposit(lambda request: response)
    assert result.is_error and "may have been sent" in result.content[0].text
    assert budget["spent_sompi"] == KAS and budget["reserved_sompi"] == 0


async def test_prepaid_deposit_commits_a_receipt_that_does_not_match_the_signed_tx() -> None:
    def lying(request: httpx.Request) -> httpx.Response:
        signature = sdk.PaymentSignature.from_header(request.headers["PAYMENT-SIGNATURE"])
        header = sdk.PaymentResponse(
            txId="f" * 64, network="kaspa:testnet-10", usdValueAtSettlement="0"
        ).to_header()
        return httpx.Response(201, headers={"PAYMENT-RESPONSE": header}, json={"tx_id": signature.txId})

    result, budget = await _deposit(lying)
    assert result.is_error and "PaymentReceiptError" in result.content[0].text
    assert budget["spent_sompi"] == KAS and budget["reserved_sompi"] == 0


async def test_prepaid_deposit_releases_when_the_gateway_forgot_the_nonce() -> None:
    result, budget = await _deposit(
        lambda request: httpx.Response(402, json={"error": "payment_expired", "message": "gone"})
    )
    assert result.is_error and "PaymentExpiredError" in result.content[0].text
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0


def _raise(exc: BaseException):
    def deposit(request: httpx.Request) -> httpx.Response:
        raise exc

    return deposit


async def test_prepaid_deposit_commits_on_payment_status_unknown() -> None:
    result, budget = await _deposit(_raise(httpx.ReadError("reset")))
    assert result.is_error and "PaymentStatusUnknownError" in result.content[0].text
    assert budget["spent_sompi"] == KAS and budget["reserved_sompi"] == 0


async def test_prepaid_deposit_commits_when_an_httpx_error_escapes_after_a_signed_send() -> None:
    result, budget = await _deposit(_raise(httpx.DecodingError("bad gzip")))
    assert result.is_error and "gateway request failed: DecodingError" in result.content[0].text
    assert budget["spent_sompi"] == KAS and budget["reserved_sompi"] == 0


async def test_prepaid_deposit_commits_on_a_cancellation_after_signing_and_reraises() -> None:
    server = make_prepaid_server(DepositGateway(_raise(asyncio.CancelledError())), session_budget_sompi=5 * KAS)
    with pytest.raises(asyncio.CancelledError):
        await server.call_tool("prepaid_deposit", {"slug": "cheap-api", "amount_kas": DEPOSIT_KAS})
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == KAS and budget["reserved_sompi"] == 0


async def test_prepaid_deposit_releases_on_a_cancellation_before_signing_and_reraises() -> None:
    class CancelQuote(PrepaidGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/prepaid/deposits/quote":
                raise asyncio.CancelledError
            return super().__call__(request)

    server = make_prepaid_server(CancelQuote(), session_budget_sompi=5 * KAS)
    with pytest.raises(asyncio.CancelledError):
        await server.call_tool("prepaid_deposit", {"slug": "cheap-api", "amount_kas": DEPOSIT_KAS})
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0


# ------------------------------------------------------------------ post-payment steps, quarantined non-2xx, prepaid receipt


@pytest.mark.parametrize("failure", [asyncio.CancelledError(), httpx.ReadError("reset")], ids=["cancelled", "read-error"])
async def test_call_with_budget_commits_when_confirming_a_credit_fails_after_a_paid_call(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    async def confirm(*args: Any, **kwargs: Any) -> Any:
        raise failure

    monkeypatch.setattr(sdk.KasGateClient, "confirm_credit", confirm)
    server = make_world_server(CreditWorld(), auto_confirm=True)
    with pytest.raises(type(failure) if isinstance(failure, asyncio.CancelledError) else Exception) as caught:
        await server.call_tool("call_with_budget", {"slug": "demo-abc123"})
    if not isinstance(failure, asyncio.CancelledError):
        assert "counts as spent" in str(caught.value)
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0


async def test_call_with_budget_commits_on_an_sdk_error_while_confirming_a_credit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def confirm(*args: Any, **kwargs: Any) -> Any:
        raise sdk.PaymentRejectedError(500, "boom", "no")  # settled False on its own: the payment was still sent

    monkeypatch.setattr(sdk.KasGateClient, "confirm_credit", confirm)
    server = make_world_server(CreditWorld(), auto_confirm=True)
    with pytest.raises(Exception) as caught:
        await server.call_tool("call_with_budget", {"slug": "demo-abc123"})
    assert "PaymentRejectedError" in str(caught.value)
    budget = await _direct_budget(server)
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0


async def test_call_with_budget_commits_a_non_2xx_without_a_receipt_after_a_signed_send() -> None:
    fake = FakeGateway()
    fake.paid_handler = lambda request, parsed: httpx.Response(400, json={"error": "bad", "message": "m"})
    server, _ = make_server(fake, session_budget_sompi=50 * KAS)
    async with Client(server) as client:
        result = await client.call_tool("call_with_budget", {"slug": "demo-abc123"})
        budget = structured(await client.call_tool("get_budget", {}))
    assert not result.is_error
    data = structured(result)
    assert data["status_code"] == 400 and data["payment"] is None and data["payment_in_flight"] is True
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0


async def test_call_with_budget_still_releases_a_response_that_never_reached_payment() -> None:
    class Gone(FakeGateway):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "not_found", "message": "m"})

    server, _ = make_server(Gone(), session_budget_sompi=50 * KAS)
    async with Client(server) as client:
        result = await client.call_tool("call_with_budget", {"slug": "demo-abc123"})
        budget = structured(await client.call_tool("get_budget", {}))
    assert not result.is_error and "payment_in_flight" not in structured(result)
    assert budget["spent_sompi"] == 0 and budget["reserved_sompi"] == 0


async def test_call_with_budget_commits_a_402_that_carries_the_prepaid_receipt_header() -> None:
    fake = FakeGateway()
    fake.paid_handler = lambda request, parsed: httpx.Response(
        402, headers={"X-KasGate-Prepaid-Receipt": "opaque"}, json={"error": "payment_expired", "message": "m"}
    )
    result, budget = await _call_with_budget(fake)
    assert result.is_error and "settled" in result.content[0].text and "PaymentExpiredError" not in result.content[0].text
    assert budget["spent_sompi"] == PRICE and budget["reserved_sompi"] == 0
    assert len(fake.signatures) == 1
