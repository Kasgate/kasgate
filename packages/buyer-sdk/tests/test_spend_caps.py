"""Tests for Python Buyer SDK local spend caps, UTC daily ledger, and X-KasGate-Agent-Key forwarding."""

from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import (
    MERCHANT as MERCHANT_ADDRESS,
)
from conftest import (
    PAYER_KEY,
    make_utxo,
)
from conftest import (
    TREASURY as TREASURY_ADDRESS,
)

from kasgate_client import (
    HEADER_AGENT_BUDGET_KEY,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    ConfigurationError,
    KasGateClient,
    LocalSpendCapError,
    PaymentRequired,
    PaymentResponse,
    PlatformFee,
    UtcDailySpendLedger,
    compute_fee_split,
    parse_kas_cap_to_sompi,
    validate_agent_budget_key,
)


def _make_402_transport(
    amount_sompi: int,
    *,
    seen_headers: list[tuple[str, str | None]] | None = None,
) -> httpx.MockTransport:
    _, fee_sompi = compute_fee_split(amount_sompi)
    challenge = PaymentRequired(
        x402Version=2,
        scheme="kaspa-exact-v1",
        network="kaspa:testnet-10",
        asset="KAS",
        amount=str(amount_sompi),
        payTo=MERCHANT_ADDRESS,
        platformFee=PlatformFee(feeTo=TREASURY_ADDRESS, feeAmount=str(fee_sompi)),
        nonce="ab" * 16,
        expiresAt="2099-01-01T00:00:00+00:00",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if seen_headers is not None:
            seen_headers.append(
                (str(request.url), request.headers.get(HEADER_AGENT_BUDGET_KEY))
            )
        if request.url.path == "/v1/directory":
            return httpx.Response(200, json={"endpoints": []})
        sig = request.headers.get(HEADER_PAYMENT_SIGNATURE)
        if sig is not None:
            from kasgate_client import PaymentSignature

            parsed_sig = PaymentSignature.from_header(sig)
            resp_hdr = PaymentResponse(
                txId=parsed_sig.txId,
                settled=True,
                network="kaspa:testnet-10",
                usdValueAtSettlement="1.00",
            ).to_header()
            return httpx.Response(
                200,
                json={"ok": True},
                headers={HEADER_PAYMENT_RESPONSE: resp_hdr},
            )
        return httpx.Response(
            402,
            json={"error": "payment_required"},
            headers={HEADER_PAYMENT_REQUIRED: challenge.to_header()},
        )

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_max_per_call_kas_exact_boundary_and_block_before_signing() -> None:
    utxo_calls = 0

    async def utxo_provider(address: str) -> list[Any]:
        nonlocal utxo_calls
        utxo_calls += 1
        return [make_utxo(0, 500_000_000, address)]

    transport_ok = _make_402_transport(60_000_000)  # exactly 0.6 KAS
    async with KasGateClient(
        PAYER_KEY,
        max_per_call_kas="0.6",
        min_output_sompi=20_000_000,
        utxo_provider=utxo_provider,
        http_client=httpx.AsyncClient(transport=transport_ok),
    ) as client:
        resp = await client.get("https://gateway.test/p/demo")
        assert resp.status_code == 200
        assert utxo_calls == 1

    # 0.6 KAS + 1 sompi -> blocked BEFORE UTXO fetch / signing
    utxo_calls_over = 0

    async def utxo_provider_over(address: str) -> list[Any]:
        nonlocal utxo_calls_over
        utxo_calls_over += 1
        return [make_utxo(0, 500_000_000, address)]

    transport_over = _make_402_transport(60_000_001)
    async with KasGateClient(
        PAYER_KEY,
        max_per_call_kas="0.6",
        min_output_sompi=20_000_000,
        utxo_provider=utxo_provider_over,
        http_client=httpx.AsyncClient(transport=transport_over),
    ) as client_over:
        with pytest.raises(LocalSpendCapError) as exc_info:
            await client_over.get("https://gateway.test/p/demo")
        assert exc_info.value.cap_kind == "max_per_call"
        assert "0.60000001 KAS" in str(exc_info.value)
        assert "0.6 KAS" in str(exc_info.value)
        assert utxo_calls_over == 0


@pytest.mark.asyncio
async def test_pay_atomic_two_output_blocked_by_local_caps_before_utxo_fetch(
    tmp_path: Path,
) -> None:
    utxo_calls = 0

    async def utxo_provider(address: str) -> list[Any]:
        nonlocal utxo_calls
        utxo_calls += 1
        return [make_utxo(0, 500_000_000, address)]

    async with KasGateClient(
        PAYER_KEY,
        max_per_call_kas="1",
        daily_limit_kas="2",
        spend_ledger_path=tmp_path / ".kasgate" / "spend-ledger.json",
        min_output_sompi=20_000_000,
        utxo_provider=utxo_provider,
    ) as client:
        with pytest.raises(LocalSpendCapError) as exc_info:
            await client.pay_atomic_two_output(
                deposit_address=MERCHANT_ADDRESS,
                swap_input_sompi=90_000_000,
                treasury_address=TREASURY_ADDRESS,
                protocol_fee_sompi=20_000_000,
                submit=lambda _tx: _noop_submit(),
            )
        assert exc_info.value.cap_kind == "max_per_call"
        assert utxo_calls == 0


async def _noop_submit() -> str:
    return "00" * 32


@pytest.mark.asyncio
async def test_daily_limit_cumulative_permissions_and_utc_midnight_rollover(
    tmp_path: Path,
) -> None:
    kasgate_dir = tmp_path / ".kasgate"
    ledger_path = kasgate_dir / "spend-ledger.json"
    current_dt = datetime(2026, 12, 25, 23, 58, 0, tzinfo=timezone.utc)
    utxo_calls = 0

    async def utxo_provider(address: str) -> list[Any]:
        nonlocal utxo_calls
        utxo_calls += 1
        return [make_utxo(utxo_calls, 1_000_000_000, address)]

    async with KasGateClient(
        PAYER_KEY,
        max_per_call_kas="1",
        daily_limit_kas="1.5",
        spend_ledger_path=ledger_path,
        now_fn=lambda: current_dt,
        min_output_sompi=20_000_000,
        utxo_provider=utxo_provider,
        http_client=httpx.AsyncClient(transport=_make_402_transport(100_000_000)),
    ) as client:
        # Call 1: 1 KAS -> allowed
        r1 = await client.get("https://gateway.test/p/demo")
        assert r1.status_code == 200
        assert utxo_calls == 1

        if os.name != "nt":
            assert stat.S_IMODE(kasgate_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600

        # Call 2 same UTC day (23:59Z): 1 + 1 = 2 > 1.5 -> blocked before signing
        current_dt = datetime(2026, 12, 25, 23, 59, 0, tzinfo=timezone.utc)
        with pytest.raises(LocalSpendCapError) as exc_info:
            await client.get("https://gateway.test/p/demo")
        assert exc_info.value.cap_kind == "daily_limit"
        assert exc_info.value.spent_today_sompi == 100_000_000
        assert utxo_calls == 1

        # Advance across UTC midnight -> 2026-12-26T00:01:00Z -> succeeds!
        current_dt = datetime(2026, 12, 26, 0, 1, 0, tzinfo=timezone.utc)
        r3 = await client.get("https://gateway.test/p/demo")
        assert r3.status_code == 200
        assert utxo_calls == 2


def test_corrupted_ledger_and_invalid_cap_values_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path = tmp_path / "spend-ledger.json"
    ledger_path.write_text("{corrupt json", encoding="utf-8")
    ledger = UtcDailySpendLedger(ledger_path)
    with pytest.raises(ConfigurationError):
        ledger.spent_today_sompi()

    bad_values: list[object] = [
        "",
        "   ",
        "NaN",
        "Infinity",
        "-Infinity",
        "-1",
        "0",
        "0.0",
        "abc",
        "1e-5",
        "0.000000001",
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.5,
        0,
        1e-9,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal(-1),
        Decimal(0),
        Decimal("0.000000001"),
        True,
        False,
        None,
    ]
    for bad in bad_values:
        with pytest.raises(ConfigurationError):
            parse_kas_cap_to_sompi(bad, "KASGATE_MAX_PER_CALL_KAS")

    monkeypatch.setenv("KASGATE_MAX_PER_CALL_KAS", "NaN")
    with pytest.raises(ConfigurationError):
        KasGateClient(PAYER_KEY)
    monkeypatch.delenv("KASGATE_MAX_PER_CALL_KAS")

    monkeypatch.setenv("KASGATE_DAILY_LIMIT_KAS", "-2")
    with pytest.raises(ConfigurationError):
        KasGateClient(PAYER_KEY)


@pytest.mark.asyncio
async def test_agent_budget_key_forwarding_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []
    budget_key = "kgb_py_sdk_scoped_key_77"

    async def utxo_provider(address: str) -> list[Any]:
        return [make_utxo(0, 500_000_000, address)]

    async with KasGateClient(
        PAYER_KEY,
        agent_budget_key=budget_key,
        min_output_sompi=20_000_000,
        utxo_provider=utxo_provider,
        http_client=httpx.AsyncClient(
            transport=_make_402_transport(60_000_000, seen_headers=seen)
        ),
    ) as client:
        await client.get("https://gateway.test/v1/directory")
        await client.get("https://gateway.test/p/demo")

    dir_calls = [k for url, k in seen if "/v1/directory" in url]
    paid_calls = [k for url, k in seen if "/p/demo" in url]
    assert dir_calls == [None]
    assert len(paid_calls) >= 2
    assert all(k == budget_key for k in paid_calls)

    # Validation: reject invalid/CRLF keys without echoing secret
    secret_bad = "kgb_secret_py_token\r\nX-Evil: 1"
    with pytest.raises(ConfigurationError) as exc_info:
        validate_agent_budget_key(secret_bad)
    assert "secret_py_token" not in str(exc_info.value)

    for bad in ("", "   ", "kgb_", "not_kgb_123", "kgb_has space", "kgb_bad\nline", 123):
        with pytest.raises(ConfigurationError):
            validate_agent_budget_key(bad)

    monkeypatch.setenv("KASGATE_AGENT_BUDGET_KEY", "bad_prefix")
    with pytest.raises(ConfigurationError):
        KasGateClient(PAYER_KEY)
