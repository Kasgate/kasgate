"""Paid-retry read timeout outlasts the gateway settle+upstream budget; a timeout after broadcast is typed."""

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
    assert any(timeout is None or (isinstance(timeout, httpx.Timeout) and timeout.read != 210) for timeout in probes)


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
    assert paid_attempts == 1
    assert gateway.signatures == []


def test_paid_read_timeout_must_be_positive(gateway: FakeGateway, make_client) -> None:
    with pytest.raises(sdk.ConfigurationError, match="paid_read_timeout_seconds"):
        make_client(gateway, paid_read_timeout_seconds=0)
    with pytest.raises(sdk.ConfigurationError, match="paid_read_timeout_seconds"):
        make_client(gateway, paid_read_timeout_seconds=-1)
