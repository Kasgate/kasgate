"""Offline tests for GateKeeper wallet, atomic spend guard, and Kaspa TN10 L1 data client."""

from __future__ import annotations

import asyncio
import inspect
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from gatekeeper.config import (
    DEFAULT_KASPA_REST_URL,
    DEFAULT_MAX_DAILY_SOMPI,
    DEFAULT_MAX_PER_CALL_SOMPI,
    MAX_SQLITE_INT,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    load_settings,
    validate_kaspa_rest_url,
    validate_tn10_address,
    validate_tx_id,
)
from gatekeeper.l1_data import (
    FeeEstimate,
    L1DataClient,
    L1DataError,
    L1NotFoundError,
    NetworkStatus,
)
from gatekeeper.spend_guard import (
    ReservationNotFoundError,
    SpendCapExceededError,
    SpendGuard,
    SpendStateError,
)
from gatekeeper.wallet import TN10Wallet, WalletError, kas_to_sompi, sompi_to_kas

VALID_PRIVKEY_HEX = "11" * 32
VALID_TX_ID = "ab" * 32
OTHER_TX_ID = "cd" * 32
MAINNET_ADDRESS = "kaspa:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc6547zhh9u4"

TN10_BLOCKDAG_OK: dict[str, Any] = {
    "networkName": "kaspa-testnet-10",
    "virtualDaaScore": "646394511",
    "blockCount": "1432470",
    "headerCount": "1432470",
    "difficulty": 1234567.5,
}


class _MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


# ---------------------------------------------------------------------------
# Config & fail-closed testnet-10 enforcement (H1, M2, L9)
# ---------------------------------------------------------------------------


def test_settings_defaults_are_testnet10_and_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "KASPA_NETWORK",
        "KASPA_REST_URL",
        "GATEKEEPER_ALLOW_LOCAL_REST_URL",
        "GATEKEEPER_DATA_DIR",
        "GATEKEEPER_WALLET_PRIVATE_KEY",
        "GATEKEEPER_WALLET_ADDRESS",
        "GATEKEEPER_MAX_PER_CALL_SOMPI",
        "GATEKEEPER_MAX_DAILY_SOMPI",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = load_settings()
    assert settings.kaspa_network == TN10_NETWORK
    assert settings.kaspa_rest_url == DEFAULT_KASPA_REST_URL
    assert settings.allow_local_rest_url is False
    assert settings.max_per_call_sompi == DEFAULT_MAX_PER_CALL_SOMPI
    assert settings.max_daily_sompi == DEFAULT_MAX_DAILY_SOMPI


@pytest.mark.parametrize("bad_network", ["kaspa:mainnet", "mainnet", "kaspa:testnet-11", "KASPA:TESTNET-10", ""])
def test_settings_reject_non_tn10_network(monkeypatch: pytest.MonkeyPatch, bad_network: str) -> None:
    monkeypatch.setenv("KASPA_NETWORK", bad_network)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()


def test_malformed_private_key_never_leaks_into_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """H1 regression: malformed GATEKEEPER_WALLET_PRIVATE_KEY must not echo into ValidationError."""
    leaked_candidate = "deadbeefcafebabe1234567890abcdef1234567890abcdef1234567890ZZZZZZ"
    monkeypatch.setenv("GATEKEEPER_WALLET_PRIVATE_KEY", leaked_candidate)
    with pytest.raises((ConfigError, ValidationError)) as exc_info:
        load_settings()
    rendered = f"{exc_info.value!s} {exc_info.value!r}"
    assert "deadbeefcafebabe" not in rendered
    assert "1234567890abcdef" not in rendered
    assert "ZZZZZZ" not in rendered


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://api.kaspa.org",
        "https://api.kaspa.org.",
        "https://api-tn10.kaspa.org.",
        "http://api-tn10.kaspa.org",
        "https://user:pass@api-tn10.kaspa.org",
        "https://api-tn10.kaspa.org?foo=bar",
        "https://169.254.169.254",
        "https://evil.example.com",
        "http://127.0.0.1:8080",
        "https://localhost:8443",
        " https://api-tn10.kaspa.org ",
    ],
)
def test_rest_url_allowlist_blocks_non_tn10_and_bypass_tricks(bad_url: str) -> None:
    """M2 regression: allowlist blocks mainnet, trailing-dot, SSRF, plaintext remote, and unopted localhost."""
    with pytest.raises(ConfigError):
        validate_kaspa_rest_url(bad_url)


def test_rest_url_allows_localhost_only_with_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_REST_URL", "http://127.0.0.1:18080")
    monkeypatch.delenv("GATEKEEPER_ALLOW_LOCAL_REST_URL", raising=False)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()

    monkeypatch.setenv("GATEKEEPER_ALLOW_LOCAL_REST_URL", "true")
    settings = load_settings()
    assert settings.kaspa_rest_url == "http://127.0.0.1:18080"
    assert settings.allow_local_rest_url is True


def test_settings_reject_mainnet_address_and_invalid_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEKEEPER_WALLET_ADDRESS", MAINNET_ADDRESS)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()

    monkeypatch.delenv("GATEKEEPER_WALLET_ADDRESS", raising=False)
    monkeypatch.setenv("GATEKEEPER_MAX_PER_CALL_SOMPI", "2000000000")
    monkeypatch.setenv("GATEKEEPER_MAX_DAILY_SOMPI", "1000000000")
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()


def test_validate_tn10_address_strict_rejects_malformed_mainnet_uppercase_and_whitespace() -> None:
    wallet = TN10Wallet(private_key_hex=VALID_PRIVKEY_HEX)
    for bad in (
        "",
        MAINNET_ADDRESS,
        wallet.address.upper(),
        f" {wallet.address} ",
        "kaspatest:not-a-valid-address",
        "kaspatest:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc655cyvcmdq",
        "bitcoin:bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh",
    ):
        with pytest.raises(ConfigError):
            validate_tn10_address(bad)
    with pytest.raises(ConfigError):
        validate_tn10_address(12345)  # type: ignore[arg-type]


def test_validate_tx_id_strict_rejects_malformed_uppercase_whitespace_and_non_str() -> None:
    for bad in ("", "abc", VALID_TX_ID.upper(), f" {VALID_TX_ID}", "g" * 64, "ab" * 31, "ab" * 33):
        with pytest.raises(ConfigError):
            validate_tx_id(bad)
    with pytest.raises(ConfigError):
        validate_tx_id(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# TN10 Wallet wrapper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wallet_derives_tn10_address_redacts_secrets_and_reads_balance() -> None:
    wallet = TN10Wallet(private_key_hex=VALID_PRIVKEY_HEX)
    assert wallet.network == TN10_NETWORK
    assert wallet.address.startswith("kaspatest:")
    assert wallet.can_sign is True
    assert VALID_PRIVKEY_HEX not in repr(wallet)
    assert VALID_PRIVKEY_HEX not in str(wallet)

    watch = TN10Wallet.watch_only(wallet.address)
    assert watch.can_sign is False
    with pytest.raises(WalletError):
        watch.to_kaspa_private_key()

    other_wallet = TN10Wallet.generate()
    assert other_wallet.address != wallet.address
    with pytest.raises(ConfigError):
        TN10Wallet(private_key_hex=VALID_PRIVKEY_HEX, address=other_wallet.address)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return httpx.Response(200, json=TN10_BLOCKDAG_OK)
        if request.url.path.endswith("/balance"):
            return httpx.Response(200, json={"address": wallet.address, "balance": 250_000_000})
        if request.url.path.endswith("/utxos"):
            return httpx.Response(200, json=[{"outpoint": {"transactionId": VALID_TX_ID, "index": 0}}])
        return httpx.Response(404)

    async with L1DataClient(transport=httpx.MockTransport(handler)) as l1:
        assert await wallet.get_balance_sompi(l1) == 250_000_000
        assert await wallet.get_balance_kas(l1) == Decimal("2.5")

    assert sompi_to_kas(150_000_000) == Decimal("1.5")
    assert kas_to_sompi("1.25") == 125_000_000
    with pytest.raises(ValueError):
        kas_to_sompi("0.000000001")


# ---------------------------------------------------------------------------
# SpendGuard: caps, no public `now=`, concurrency, persistence, permissions
# ---------------------------------------------------------------------------


def test_spend_guard_public_api_has_no_now_parameter() -> None:
    """M1 regression: callers must not be able to bypass daily caps via a `now=` kwarg."""
    for method in (SpendGuard.reserve, SpendGuard.commit, SpendGuard.release, SpendGuard.get_spend_summary):
        assert "now" not in inspect.signature(method).parameters


def test_spend_guard_cap_boundaries_commit_release_and_day_rollover(tmp_path: Path) -> None:
    day1 = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    day2 = day1 + timedelta(days=1)
    clock = _MutableClock(day1)

    guard = SpendGuard(tmp_path / "ledger", max_per_call_sompi=100, max_daily_sompi=250, clock=clock)

    # L4: restrictive permissions on directory and db file
    dir_mode = stat.S_IMODE(os.stat(tmp_path / "ledger").st_mode)
    db_mode = stat.S_IMODE(os.stat(guard.db_path).st_mode)
    assert dir_mode == 0o700
    assert db_mode == 0o600

    with pytest.raises(SpendCapExceededError):
        guard.reserve(101)

    r1 = guard.reserve(100, memo="call-1")
    r2 = guard.reserve(100, memo="call-2")
    with pytest.raises(SpendCapExceededError):
        guard.reserve(51)

    r3 = guard.reserve(50, memo="call-3")
    s1 = guard.get_spend_summary()
    assert s1.today_spent_sompi == 250
    assert s1.remaining_daily_sompi == 0
    assert s1.calls_today == 3

    guard.release(r2.reservation_id)
    s2 = guard.get_spend_summary()
    assert s2.today_spent_sompi == 150
    assert s2.remaining_daily_sompi == 100
    assert s2.calls_today == 2

    committed = guard.commit(r1.reservation_id, actual_sompi=80, tx_id=VALID_TX_ID)
    assert committed.status == "committed"
    assert committed.amount_sompi == 80
    assert committed.tx_id == VALID_TX_ID

    # Idempotent re-commit with matching values succeeds; mismatched tx_id or amount fails
    assert guard.commit(r1.reservation_id, actual_sompi=80, tx_id=VALID_TX_ID) == committed
    with pytest.raises(SpendStateError):
        guard.commit(r1.reservation_id, actual_sompi=80, tx_id=OTHER_TX_ID)
    with pytest.raises(SpendStateError):
        guard.commit(r1.reservation_id, actual_sompi=90)

    with pytest.raises(SpendStateError):
        guard.release(r1.reservation_id)
    with pytest.raises(SpendStateError):
        guard.commit(r2.reservation_id)
    with pytest.raises(ReservationNotFoundError):
        guard.release("nonexistent")

    # Advancing injected clock to next UTC day resets daily allowance
    clock.current = day2
    s_day2 = guard.get_spend_summary()
    assert s_day2.today_spent_sompi == 0
    assert s_day2.remaining_daily_sompi == 250
    r4 = guard.reserve(100)
    assert r4.utc_day == "2026-12-12"
    guard.release(r3.reservation_id)


def test_spend_guard_rejects_bad_types_bounds_and_long_memo(tmp_path: Path) -> None:
    """L5 regression: reject float, bool, >2^63-1 caps/amounts, and oversized/non-str memo."""
    with pytest.raises(ConfigError):
        SpendGuard(tmp_path / "f1", max_per_call_sompi=1.5, max_daily_sompi=10)  # type: ignore[arg-type]
    with pytest.raises(ConfigError):
        SpendGuard(tmp_path / "f2", max_per_call_sompi=10, max_daily_sompi=MAX_SQLITE_INT + 1)
    with pytest.raises(ConfigError):
        SpendGuard(tmp_path / "f3", max_per_call_sompi=True, max_daily_sompi=10)

    guard = SpendGuard(tmp_path / "valid", max_per_call_sompi=100, max_daily_sompi=200)
    with pytest.raises(ValueError):
        guard.reserve(10, memo="x" * 257)
    with pytest.raises(ValueError):
        guard.reserve(10, memo=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        guard.reserve(MAX_SQLITE_INT + 1)


def test_spend_guard_persists_across_restarts(tmp_path: Path) -> None:
    data_dir = tmp_path / "persist"
    clock = _MutableClock(datetime(2026, 12, 11, 12, 0, tzinfo=UTC))

    guard_a = SpendGuard(data_dir, max_per_call_sompi=60, max_daily_sompi=100, clock=clock)
    res = guard_a.reserve(60, memo="before-restart")
    guard_a.commit(res.reservation_id, actual_sompi=40, tx_id=VALID_TX_ID)

    guard_b = SpendGuard(data_dir, max_per_call_sompi=60, max_daily_sompi=100, clock=clock)
    summary = guard_b.get_spend_summary()
    assert summary.today_spent_sompi == 40
    assert summary.remaining_daily_sompi == 60
    assert summary.calls_today == 1

    r_ok = guard_b.reserve(60)
    assert r_ok.amount_sompi == 60
    with pytest.raises(SpendCapExceededError):
        guard_b.reserve(1)


def test_spend_guard_concurrent_reservations_never_exceed_daily_cap(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 11, 14, 0, tzinfo=UTC))
    guard = SpendGuard(tmp_path / "concurrent", max_per_call_sompi=10, max_daily_sompi=50, clock=clock)

    def try_reserve(_: int) -> bool:
        try:
            guard.reserve(10)
            return True
        except SpendCapExceededError:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(try_reserve, range(25)))

    assert sum(outcomes) == 5
    summary = guard.get_spend_summary()
    assert summary.today_spent_sompi == 50
    assert summary.remaining_daily_sompi == 0
    assert summary.calls_today == 5


@pytest.mark.asyncio
async def test_spend_guard_concurrent_asyncio_tasks_never_exceed_daily_cap(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 11, 15, 0, tzinfo=UTC))
    guard = SpendGuard(tmp_path / "async_concurrent", max_per_call_sompi=25, max_daily_sompi=100, clock=clock)

    async def worker() -> bool:
        def _run() -> bool:
            try:
                guard.reserve(25)
                return True
            except SpendCapExceededError:
                return False

        return await asyncio.to_thread(_run)

    outcomes = await asyncio.gather(*(worker() for _ in range(16)))
    assert sum(outcomes) == 4
    assert guard.get_spend_summary().today_spent_sompi == 100


# ---------------------------------------------------------------------------
# L1DataClient: startup network check, byte cap, deadline, RecursionError, strict models
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l1_data_network_status_fee_estimate_address_and_tx() -> None:
    wallet = TN10Wallet(private_key_hex=VALID_PRIVKEY_HEX)
    fixed_time = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
    blockdag_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal blockdag_calls
        path = request.url.path
        if path == "/info/blockdag":
            blockdag_calls += 1
            return httpx.Response(200, json=TN10_BLOCKDAG_OK)
        if path == "/info/virtual-chain-blue-score":
            return httpx.Response(200, json={"blueScore": 634721853})
        if path == "/info/kaspad":
            return httpx.Response(200, json={"mempoolSize": "3", "isSynced": True})
        if path == "/info/fee-estimate":
            return httpx.Response(
                200,
                json={
                    "priorityBucket": {"feerate": 2.5},
                    "normalBuckets": [{"feerate": 1.25}],
                    "lowBuckets": [{"feerate": 1.0}],
                },
            )
        if path == f"/addresses/{wallet.address}/balance":
            return httpx.Response(200, json={"address": wallet.address, "balance": 500_000_000})
        if path == f"/addresses/{wallet.address}/utxos":
            return httpx.Response(200, json=[{"id": 1}, {"id": 2}])
        if path == f"/transactions/{VALID_TX_ID}":
            return httpx.Response(
                200,
                json={
                    "transaction_id": VALID_TX_ID,
                    "is_accepted": True,
                    "block_time": 1733900000000,
                    "inputs": [{"previous_outpoint_hash": "00" * 32}],
                    "outputs": [{"amount": 100_000_000}, {"amount": 49_990_000}],
                },
            )
        return httpx.Response(404)

    async with L1DataClient(transport=httpx.MockTransport(handler), clock=lambda: fixed_time) as l1:
        # Calling fee_estimate first triggers one-time /info/blockdag verification
        fee = await l1.get_fee_estimate()
        assert blockdag_calls == 1
        assert fee.priority_feerate_sompi_per_mass == 2.5
        assert fee.normal_feerate_sompi_per_mass == 1.25
        assert fee.low_feerate_sompi_per_mass == 1.0
        assert fee.estimated_tx_fee_sompi == 5090

        # Subsequent address/tx calls reuse cached verification
        addr = await l1.get_address_summary(wallet.address)
        assert blockdag_calls == 1
        assert addr.balance_sompi == 500_000_000
        assert addr.utxo_count == 2

        tx = await l1.get_tx_summary(VALID_TX_ID)
        assert blockdag_calls == 1
        assert tx.accepted is True
        assert tx.block_time == 1733900000000
        assert tx.inputs_count == 1
        assert tx.outputs_count == 2
        assert tx.total_output_sompi == 149_990_000

        status = await l1.get_network_status()
        assert status.network == TN10_NETWORK
        assert status.virtual_daa_score == 646394511
        assert status.blue_score == 634721853
        assert status.block_count == 1432470
        assert status.header_count == 1432470
        assert status.difficulty == 1234567.5
        assert status.mempool_size == 3
        assert status.is_synced is True
        assert status.sampled_at == fixed_time


@pytest.mark.asyncio
async def test_l1_data_rejects_mainnet_node_on_any_endpoint() -> None:
    """M2 regression: non-status endpoints fail closed when upstream node reports mainnet."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return httpx.Response(
                200,
                json={
                    "networkName": "kaspa-mainnet",
                    "virtualDaaScore": "100",
                    "blockCount": "10",
                    "headerCount": "10",
                    "difficulty": 1.0,
                },
            )
        return httpx.Response(
            200,
            json={
                "priorityBucket": {"feerate": 1.0},
                "normalBuckets": [{"feerate": 1.0}],
                "lowBuckets": [{"feerate": 1.0}],
            },
        )

    async with L1DataClient(transport=httpx.MockTransport(handler)) as l1:
        with pytest.raises(L1DataError, match="non-testnet-10"):
            await l1.get_fee_estimate()


@pytest.mark.asyncio
async def test_l1_data_rejects_mainnet_and_malformed_inputs_before_http() -> None:
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    async with L1DataClient(transport=httpx.MockTransport(handler)) as l1:
        with pytest.raises(ConfigError):
            await l1.get_address_summary(MAINNET_ADDRESS)
        with pytest.raises(ConfigError):
            await l1.get_address_summary("kaspatest:bad")
        with pytest.raises(ConfigError):
            await l1.get_tx_summary("not-64-hex")
        assert called is False


@pytest.mark.asyncio
async def test_l1_data_enforces_response_byte_cap_and_handles_deep_json_recursion() -> None:
    """M3 regression: oversized bodies are aborted by byte cap; deeply nested JSON raises L1DataError."""
    oversized_body = b"[" + (b"{}," * 25000) + b"{}]"
    deep_json = ("[" * 20000) + ("]" * 20000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return httpx.Response(200, json=TN10_BLOCKDAG_OK)
        if request.url.path == "/info/fee-estimate":
            return httpx.Response(200, content=deep_json.encode("utf-8"))
        if request.url.path.endswith("/balance"):
            return httpx.Response(200, json={"balance": 100})
        if request.url.path.endswith("/utxos"):
            return httpx.Response(200, content=oversized_body)
        return httpx.Response(404)

    wallet = TN10Wallet(private_key_hex=VALID_PRIVKEY_HEX)
    async with L1DataClient(
        transport=httpx.MockTransport(handler),
        max_response_bytes=65536,
    ) as l1:
        with pytest.raises(L1DataError, match="invalid JSON"):
            await l1.get_fee_estimate()
        with pytest.raises(L1DataError, match="byte cap"):
            await l1.get_address_summary(wallet.address)


@pytest.mark.asyncio
async def test_l1_data_rejects_tx_id_mismatch_and_extreme_feerate_and_bad_ctor() -> None:
    """L6, L7, L8 regression: tx_id mismatch, extreme feerate ceiling, invalid constructor params."""
    with pytest.raises(ConfigError):
        L1DataClient(timeout_seconds=float("nan"))
    with pytest.raises(ConfigError):
        L1DataClient(timeout_seconds=True)
    with pytest.raises(ConfigError):
        L1DataClient(max_retries=99)
    with pytest.raises(ConfigError):
        L1DataClient(max_response_bytes=10)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return httpx.Response(200, json=TN10_BLOCKDAG_OK)
        if request.url.path == "/info/fee-estimate":
            return httpx.Response(
                200,
                json={
                    "priorityBucket": {"feerate": 1e300},
                    "normalBuckets": [{"feerate": 1.0}],
                    "lowBuckets": [{"feerate": 1.0}],
                },
            )
        if request.url.path == f"/transactions/{VALID_TX_ID}":
            return httpx.Response(
                200,
                json={
                    "transaction_id": OTHER_TX_ID,
                    "is_accepted": True,
                    "inputs": [],
                    "outputs": [],
                },
            )
        return httpx.Response(404)

    async with L1DataClient(transport=httpx.MockTransport(handler)) as l1:
        with pytest.raises(L1DataError, match="sanity ceiling"):
            await l1.get_fee_estimate()
        with pytest.raises(L1DataError, match="does not match"):
            await l1.get_tx_summary(VALID_TX_ID)


@pytest.mark.asyncio
async def test_l1_data_bounded_retries_and_strict_models() -> None:
    fee_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fee_attempts
        if request.url.path == "/info/blockdag":
            return httpx.Response(200, json=TN10_BLOCKDAG_OK)
        if request.url.path == "/info/fee-estimate":
            fee_attempts += 1
            if fee_attempts == 1:
                return httpx.Response(503, text="busy")
            return httpx.Response(
                200,
                json={
                    "priorityBucket": {"feerate": 1.0},
                    "normalBuckets": [{"feerate": 1.0}],
                    "lowBuckets": [{"feerate": 1.0}],
                },
            )
        return httpx.Response(404)

    async with L1DataClient(
        transport=httpx.MockTransport(handler),
        max_retries=2,
        retry_backoff_seconds=0.0,
    ) as l1:
        fee = await l1.get_fee_estimate()
        assert fee_attempts == 2
        assert fee.estimated_tx_fee_sompi == 2036
        with pytest.raises(L1NotFoundError):
            await l1.get_tx_summary(VALID_TX_ID)

    with pytest.raises(ValidationError):
        NetworkStatus(
            network=TN10_NETWORK,
            virtual_daa_score=1,
            blue_score=1,
            block_count=1,
            header_count=1,
            difficulty=1.0,
            mempool_size=0,
            is_synced=True,
            sampled_at=datetime.now(UTC),
            unexpected_field=True,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        FeeEstimate(
            priority_feerate_sompi_per_mass=1.0,
            normal_feerate_sompi_per_mass=1.0,
            low_feerate_sompi_per_mass=1.0,
            estimated_tx_fee_sompi=1,
            sampled_at=datetime.now(UTC),
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        GateKeeperSettings(KASPA_NETWORK=TN10_NETWORK, unknown_setting=1)  # type: ignore[call-arg]
