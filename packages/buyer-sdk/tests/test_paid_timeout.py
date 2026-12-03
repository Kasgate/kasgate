"""Paid read timeout outlasts the gateway settle+upstream budget; a failure after the signed send is typed."""

from __future__ import annotations

import httpx
import kasgate_client as sdk
import pytest
from conftest import FakeGateway
from kasgate_client.constants import DEFAULT_PAID_READ_TIMEOUT_SECONDS


def test_default_paid_read_timeout_is_above_settlement_plus_upstream_caps() -> None:
    from kasgate_client.constants import (
        GATEWAY_SETTLEMENT_TIMEOUT_MAX_SECONDS,
        GATEWAY_UPSTREAM_TIMEOUT_MAX_SECONDS,
    )

    assert GATEWAY_SETTLEMENT_TIMEOUT_MAX_SECONDS == 60.0
    assert GATEWAY_UPSTREAM_TIMEOUT_MAX_SECONDS == 120.0
    assert DEFAULT_PAID_READ_TIMEOUT_SECONDS == (
        GATEWAY_SETTLEMENT_TIMEOUT_MAX_SECONDS
        + GATEWAY_UPSTREAM_TIMEOUT_MAX_SECONDS
        + 30.0
    )


async def test_paid_retry_uses_its_own_read_timeout_not_the_probe_timeout(
    gateway: FakeGateway, make_client
) -> None:
    client = make_client(gateway, paid_read_timeout_seconds=210)
    recorded: list[tuple[bool, httpx.Timeout | None]] = []
    original = client._http.request

    async def spy(method, url, **kwargs):
        headers = httpx.Headers(kwargs.get("headers") or {})
        recorded.append(
            (headers.get("PAYMENT-SIGNATURE") is not None, kwargs.get("timeout"))
        )
        return await original(method, url, **kwargs)

    client._http.request = spy  # type: ignore[method-assign]
    response = await client.get("/p/demo")
    assert response.status_code == 200
    paid = [timeout for is_paid, timeout in recorded if is_paid]
    probes = [timeout for is_paid, timeout in recorded if not is_paid]
    assert probes, "expected a 402 or manifest probe with no payment signature"
    assert paid and all(isinstance(timeout, httpx.Timeout) for timeout in paid)
    assert all(timeout.read == 210 for timeout in paid)  # type: ignore[union-attr]
    # The 402 probe uses the client default (no per-request timeout). Manifest/catalog lookups may pass their own short timeout.
    assert any(
        timeout is None or (isinstance(timeout, httpx.Timeout) and timeout.read != 210)
        for timeout in probes
    )


async def test_timeout_after_broadcast_raises_status_unknown_with_txid_and_does_not_repay(
    gateway: FakeGateway, make_client
) -> None:
    client = make_client(gateway, paid_read_timeout_seconds=0.05)
    original = client._http.request
    paid_attempts = 0

    async def boom(method, url, **kwargs):
        nonlocal paid_attempts
        headers = httpx.Headers(kwargs.get("headers") or {})
        if headers.get("PAYMENT-SIGNATURE") is not None:
            paid_attempts += 1
            timeout = kwargs.get("timeout")
            assert isinstance(timeout, httpx.Timeout) and timeout.read == 0.05
            raise httpx.ReadTimeout("timed out")
        return await original(method, url, **kwargs)

    client._http.request = boom  # type: ignore[method-assign]
    with pytest.raises(sdk.PaymentStatusUnknownError) as caught:
        await client.get("/p/demo")
    assert caught.value.tx_id
    assert caught.value.tx_id in str(caught.value)
    assert "/v1/receipts/" in str(caught.value)
    assert "may have been sent" in str(caught.value)
    assert "was broadcast" not in str(caught.value)
    assert paid_attempts == 1
    assert gateway.signatures == []


def test_paid_read_timeout_must_be_positive(gateway: FakeGateway, make_client) -> None:
    with pytest.raises(sdk.ConfigurationError, match="paid_read_timeout_seconds"):
        make_client(gateway, paid_read_timeout_seconds=0)
    with pytest.raises(sdk.ConfigurationError, match="paid_read_timeout_seconds"):
        make_client(gateway, paid_read_timeout_seconds=-1)


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("server disconnected"),
        httpx.WriteError("connection reset while writing"),
        httpx.ReadError("connection reset while reading"),
        httpx.CloseError("connection closed"),
    ],
    ids=["connect", "remote-protocol", "write", "read", "close"],
)
async def test_network_error_after_signed_send_raises_status_unknown_and_does_not_repay(
    gateway: FakeGateway, make_client, exc: httpx.TransportError
) -> None:
    client = make_client(gateway)
    original = client._http.request
    paid_attempts = 0

    async def boom(method, url, **kwargs):
        nonlocal paid_attempts
        headers = httpx.Headers(kwargs.get("headers") or {})
        if headers.get("PAYMENT-SIGNATURE") is not None:
            paid_attempts += 1
            raise exc
        return await original(method, url, **kwargs)

    client._http.request = boom  # type: ignore[method-assign]
    with pytest.raises(sdk.PaymentStatusUnknownError) as caught:
        await client.get("/p/demo")
    assert caught.value.tx_id
    assert "may have been sent" in str(caught.value)
    assert caught.value.tx_id in str(caught.value)
    assert f"/v1/receipts/{caught.value.tx_id}" in str(caught.value)
    assert paid_attempts == 1


async def test_connect_error_before_signing_is_unchanged(
    gateway: FakeGateway, make_client
) -> None:
    client = make_client(gateway)

    async def boom(method, url, **kwargs):
        headers = httpx.Headers(kwargs.get("headers") or {})
        if headers.get("PAYMENT-SIGNATURE") is None:
            raise httpx.ConnectError("connection refused")
        raise AssertionError("signed request should not be attempted")

    client._http.request = boom  # type: ignore[method-assign]
    with pytest.raises(httpx.ConnectError, match="connection refused"):
        await client.get("/p/demo")


async def test_prepaid_deposit_uses_paid_read_timeout_not_the_quote_timeout(
    make_client,
) -> None:
    from test_prepaid import DEPOSIT, PrepaidGateway

    gateway = PrepaidGateway()
    client = make_client(gateway, paid_read_timeout_seconds=210)
    recorded: list[tuple[str, object]] = []
    original = client._http.request

    async def spy(method, url, **kwargs):
        recorded.append((httpx.URL(url).path, kwargs.get("timeout")))
        return await original(method, url, **kwargs)

    client._http.request = spy  # type: ignore[method-assign]
    receipt = await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
    assert receipt.tx_id == gateway.deposit_tx
    quotes = [
        timeout
        for path, timeout in recorded
        if path.endswith("/v1/prepaid/deposits/quote")
    ]
    deposits = [
        timeout for path, timeout in recorded if path.endswith("/v1/prepaid/deposits")
    ]
    assert quotes and all(
        not isinstance(timeout, httpx.Timeout) or timeout.read != 210
        for timeout in quotes
    )
    assert deposits and all(
        isinstance(timeout, httpx.Timeout) and timeout.read == 210
        for timeout in deposits
    )


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("server disconnected"),
        httpx.WriteError("connection reset while writing"),
        httpx.ReadError("connection reset while reading"),
        httpx.CloseError("connection closed"),
    ],
    ids=["timeout", "connect", "remote-protocol", "write", "read", "close"],
)
async def test_prepaid_deposit_network_error_after_signed_send_raises_status_unknown(
    make_client, exc: httpx.TransportError
) -> None:
    from test_prepaid import DEPOSIT, PrepaidGateway

    gateway = PrepaidGateway()
    client = make_client(gateway)
    original = client._http.request
    signed_attempts = 0

    async def boom(method, url, **kwargs):
        nonlocal signed_attempts
        path = httpx.URL(url).path
        headers = httpx.Headers(kwargs.get("headers") or {})
        if (
            path.endswith("/v1/prepaid/deposits")
            and headers.get("PAYMENT-SIGNATURE") is not None
        ):
            signed_attempts += 1
            timeout = kwargs.get("timeout")
            assert isinstance(timeout, httpx.Timeout)
            raise exc
        return await original(method, url, **kwargs)

    client._http.request = boom  # type: ignore[method-assign]
    with pytest.raises(sdk.PaymentStatusUnknownError) as caught:
        await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
    assert caught.value.tx_id
    assert "may have been sent" in str(caught.value)
    assert f"/v1/receipts/{caught.value.tx_id}" in str(caught.value)
    assert signed_attempts == 1


async def test_prepaid_deposit_connect_error_on_quote_is_unchanged(make_client) -> None:
    from test_prepaid import DEPOSIT, PrepaidGateway

    gateway = PrepaidGateway()
    client = make_client(gateway)
    original = client._http.request

    async def boom(method, url, **kwargs):
        path = httpx.URL(url).path
        if path.endswith("/v1/prepaid/deposits/quote"):
            raise httpx.ConnectError("connection refused")
        return await original(method, url, **kwargs)

    client._http.request = boom  # type: ignore[method-assign]
    with pytest.raises(httpx.ConnectError, match="connection refused"):
        await client.prepaid_deposit("http://gateway.test", "weather", DEPOSIT)
