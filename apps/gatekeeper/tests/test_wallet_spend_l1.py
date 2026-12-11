"""Offline unit and concurrency tests for GateKeeper config, TN10 wallet, spend guard, and L1 data client."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from kaspa import PrivateKey
from pydantic import SecretStr, ValidationError

from gatekeeper.config import (
    DEFAULT_KASPA_REST_URL,
    DEFAULT_MAX_DAILY_SOMPI,
    DEFAULT_MAX_PER_CALL_SOMPI,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    load_settings,
    validate_tn10_address,
    validate_tx_id,
)
from gatekeeper.l1_data import (
    STANDARD_TX_MASS,
    AddressSummary,
    FeeEstimate,
    L1DataClient,
    L1DataError,
    L1NotFoundError,
    NetworkStatus,
    TxSummary,
)
from gatekeeper.spend_guard import (
    ReservationNotFoundError,
    SpendCapExceededError,
    SpendGuard,
    SpendStateError,
    SpendSummary,
)
from gatekeeper.wallet import TN10Wallet, WalletError, kas_to_sompi, sompi_to_kas

TEST_PRIVKEY_HEX = "11" * 32
TEST_TN10_ADDRESS = PrivateKey(TEST_PRIVKEY_HEX).to_public_key().to_address("testnet").to_string()
TEST_MAINNET_ADDRESS = PrivateKey(TEST_PRIVKEY_HEX).to_public_key().to_address("mainnet").to_string()
OTHER_TN10_ADDRESS = PrivateKey("22" * 32).to_public_key().to_address("testnet").to_string()
TEST_TX_ID = "ab" * 32
FIXED_NOW = datetime(2026, 12, 11, 8, 30, 0, tzinfo=UTC)


def _json_response(status_code: int, payload: Any) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        content=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


# ---------------------------------------------------------------- config


def test_settings_defaults_are_testnet10_and_safe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "KASPA_NETWORK",
        "KASPA_REST_URL",
        "GATEKEEPER_DATA_DIR",
        "GATEKEEPER_WALLET_PRIVATE_KEY",
        "GATEKEEPER_WALLET_ADDRESS",
        "GATEKEEPER_MAX_PER_CALL_SOMPI",
        "GATEKEEPER_MAX_DAILY_SOMPI",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GATEKEEPER_DATA_DIR", str(tmp_path))

    settings = load_settings()
    assert settings.kaspa_network == TN10_NETWORK
    assert settings.kaspa_rest_url == DEFAULT_KASPA_REST_URL
    assert settings.max_per_call_sompi == DEFAULT_MAX_PER_CALL_SOMPI
    assert settings.max_daily_sompi == DEFAULT_MAX_DAILY_SOMPI
    assert settings.gatekeeper_data_dir == tmp_path


@pytest.mark.parametrize("bad_network", ["kaspa:mainnet", "mainnet", "kaspa:testnet-11", ""])
def test_settings_reject_non_tn10_network(monkeypatch: pytest.MonkeyPatch, bad_network: str) -> None:
    monkeypatch.setenv("KASPA_NETWORK", bad_network)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()


def test_settings_reject_mainnet_address_and_mainnet_rest_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_NETWORK", TN10_NETWORK)
    monkeypatch.setenv("GATEKEEPER_WALLET_ADDRESS", TEST_MAINNET_ADDRESS)
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()

    monkeypatch.delenv("GATEKEEPER_WALLET_ADDRESS", raising=False)
    monkeypatch.setenv("KASPA_REST_URL", "https://api.kaspa.org")
    with pytest.raises((ConfigError, ValidationError)):
        load_settings()


def test_settings_reject_per_call_cap_exceeding_daily_cap() -> None:
    with pytest.raises((ConfigError, ValidationError)):
        GateKeeperSettings(
            GATEKEEPER_MAX_PER_CALL_SOMPI=2_000_000_000,
            GATEKEEPER_MAX_DAILY_SOMPI=1_000_000_000,
        )


@pytest.mark.parametrize(
    "bad_address",
    [
        "",
        TEST_MAINNET_ADDRESS,
        "kaspatest:not-a-valid-address",
        TEST_TN10_ADDRESS[:-1] + ("q" if TEST_TN10_ADDRESS[-1] != "q" else "p"),
        "bitcoin:bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh",
    ],
)
def test_validate_tn10_address_rejects_malformed_and_mainnet(bad_address: str) -> None:
    with pytest.raises(ConfigError):
        validate_tn10_address(bad_address)


@pytest.mark.parametrize("bad_tx", ["", "abc", "g" * 64, "ab" * 31, "ab" * 33])
def test_validate_tx_id_rejects_malformed(bad_tx: str) -> None:
    with pytest.raises(ConfigError):
        validate_tx_id(bad_tx)


# ---------------------------------------------------------------- wallet


async def test_wallet_derives_tn10_address_redacts_secrets_and_reads_balance() -> None:
    wallet = TN10Wallet(private_key_hex=SecretStr(TEST_PRIVKEY_HEX))
    assert wallet.network == TN10_NETWORK
    assert wallet.address == TEST_TN10_ADDRESS
    assert wallet.can_sign is True
    assert wallet.public_key_hex is not None

    # Private key must never appear in repr or str.
    assert TEST_PRIVKEY_HEX not in repr(wallet)
    assert TEST_PRIVKEY_HEX not in str(wallet)

    # Generated wallet is always valid kaspatest:
    generated = TN10Wallet.generate()
    assert generated.address.startswith("kaspatest:")
    assert generated.can_sign is True

    # Watch-only wallet cannot sign and rejects mainnet addresses.
    watch = TN10Wallet.watch_only(TEST_TN10_ADDRESS)
    assert watch.can_sign is False
    with pytest.raises(WalletError):
        watch.to_kaspa_private_key()
    with pytest.raises(ConfigError):
        TN10Wallet.watch_only(TEST_MAINNET_ADDRESS)

    # Mismatched address + private key fails closed.
    with pytest.raises(ConfigError):
        TN10Wallet(private_key_hex=TEST_PRIVKEY_HEX, address=OTHER_TN10_ADDRESS)

    # Balance helpers via injectable transport.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/balance"):
            return _json_response(200, {"address": TEST_TN10_ADDRESS, "balance": 250_000_000})
        if request.url.path.endswith("/utxos"):
            return _json_response(200, [{"outpoint": {"transactionId": TEST_TX_ID, "index": 0}}])
        return _json_response(404, {"detail": "not found"})

    async with L1DataClient(transport=httpx.MockTransport(handler), clock=lambda: FIXED_NOW) as l1:
        assert await wallet.get_balance_sompi(l1) == 250_000_000
        assert await wallet.get_balance_kas(l1) == Decimal("2.5")

    assert sompi_to_kas(150_000_000) == Decimal("1.5")
    assert kas_to_sompi("1.5") == 150_000_000
    with pytest.raises(ValueError):
        kas_to_sompi("0.000000001")


# ---------------------------------------------------------------- spend_guard


def test_spend_guard_cap_boundaries_commit_release_and_day_rollover(tmp_path: Path) -> None:
    current_time = [FIXED_NOW]
    guard = SpendGuard(
        tmp_path,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=250_000_000,
        clock=lambda: current_time[0],
    )

    # Per-call cap boundary: +1 sompi fails closed.
    with pytest.raises(SpendCapExceededError):
        guard.reserve(100_000_001)

    # Exact per-call cap succeeds.
    r1 = guard.reserve(100_000_000, memo="call-1")
    r2 = guard.reserve(100_000_000, memo="call-2")
    r3 = guard.reserve(50_000_000, memo="call-3")

    # Daily cap reached (250_000_000 / 250_000_000): even 1 sompi is refused.
    with pytest.raises(SpendCapExceededError):
        guard.reserve(1)

    summary = guard.get_spend_summary()
    assert summary == SpendSummary(
        today_spent_sompi=250_000_000,
        remaining_daily_sompi=0,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=250_000_000,
        calls_today=3,
    )

    # Releasing r3 frees 50_000_000 immediately.
    guard.release(r3.reservation_id)
    summary_after_release = guard.get_spend_summary()
    assert summary_after_release.today_spent_sompi == 200_000_000
    assert summary_after_release.remaining_daily_sompi == 50_000_000
    assert summary_after_release.calls_today == 2

    # Committing r1 with a lower actual_sompi frees the difference.
    c1 = guard.commit(r1.reservation_id, actual_sompi=80_000_000, tx_id=TEST_TX_ID)
    assert c1.status == "committed"
    assert c1.amount_sompi == 80_000_000
    assert c1.tx_id == TEST_TX_ID
    assert guard.get_spend_summary().today_spent_sompi == 180_000_000
    assert guard.get_spend_summary().remaining_daily_sompi == 70_000_000

    # Invalid transitions fail closed.
    with pytest.raises(SpendStateError):
        guard.release(r1.reservation_id)
    with pytest.raises(SpendStateError):
        guard.commit(r3.reservation_id)
    with pytest.raises(ReservationNotFoundError):
        guard.commit("nonexistent")
    with pytest.raises(ReservationNotFoundError):
        guard.release("nonexistent")

    # Commit r2 at reserved amount.
    guard.commit(r2.reservation_id)

    # Next UTC day resets daily spend budget.
    current_time[0] = FIXED_NOW + timedelta(days=1)
    next_day = guard.get_spend_summary()
    assert next_day.today_spent_sompi == 0
    assert next_day.remaining_daily_sompi == 250_000_000
    assert next_day.calls_today == 0
    r_next = guard.reserve(100_000_000)
    assert r_next.utc_day == "2026-12-12"


def test_spend_guard_persists_across_restarts(tmp_path: Path) -> None:
    guard1 = SpendGuard(
        tmp_path,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=200_000_000,
        clock=lambda: FIXED_NOW,
    )
    r1 = guard1.reserve(90_000_000, memo="before-restart")
    guard1.commit(r1.reservation_id, tx_id=TEST_TX_ID)
    r2 = guard1.reserve(60_000_000, memo="in-flight-at-restart")

    # Simulate restart with a brand-new SpendGuard instance on the same GATEKEEPER_DATA_DIR.
    guard2 = SpendGuard(
        tmp_path,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=200_000_000,
        clock=lambda: FIXED_NOW,
    )
    summary = guard2.get_spend_summary()
    assert summary.today_spent_sompi == 150_000_000
    assert summary.remaining_daily_sompi == 50_000_000
    assert summary.calls_today == 2

    with pytest.raises(SpendCapExceededError):
        guard2.reserve(50_000_001)

    guard2.release(r2.reservation_id)
    assert guard2.get_spend_summary().remaining_daily_sompi == 110_000_000


def test_spend_guard_concurrent_reservations_never_exceed_daily_cap(tmp_path: Path) -> None:
    guard = SpendGuard(
        tmp_path,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=500_000_000,
        clock=lambda: FIXED_NOW,
    )

    def try_reserve(_: int) -> bool:
        try:
            guard.reserve(100_000_000)
            return True
        except SpendCapExceededError:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(try_reserve, range(24)))

    assert sum(results) == 5
    summary = guard.get_spend_summary()
    assert summary.today_spent_sompi == 500_000_000
    assert summary.remaining_daily_sompi == 0
    assert summary.calls_today == 5


async def test_spend_guard_concurrent_asyncio_tasks_never_exceed_daily_cap(tmp_path: Path) -> None:
    guard = SpendGuard(
        tmp_path,
        max_per_call_sompi=100_000_000,
        max_daily_sompi=300_000_000,
        clock=lambda: FIXED_NOW,
    )

    async def worker() -> bool:
        try:
            await asyncio.to_thread(guard.reserve, 100_000_000)
            return True
        except SpendCapExceededError:
            return False

    outcomes = await asyncio.gather(*(worker() for _ in range(15)))
    assert sum(outcomes) == 3
    assert guard.get_spend_summary().today_spent_sompi == 300_000_000


# ---------------------------------------------------------------- l1_data


async def test_l1_data_network_status_fee_estimate_address_and_tx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/info/blockdag":
            return _json_response(
                200,
                {
                    "networkName": "kaspa-testnet-10",
                    "virtualDaaScore": "646408733",
                    "blockCount": "1425067",
                    "headerCount": "1425067",
                    "difficulty": 1439486.75,
                },
            )
        if path == "/info/virtual-chain-blue-score":
            return _json_response(200, {"blueScore": 634736706})
        if path == "/info/kaspad":
            return _json_response(200, {"mempoolSize": "927", "isSynced": True})
        if path == "/info/fee-estimate":
            return _json_response(
                200,
                {
                    "priorityBucket": {"feerate": 660, "estimatedSeconds": 0.1},
                    "normalBuckets": [{"feerate": 191, "estimatedSeconds": 3.9}],
                    "lowBuckets": [{"feerate": 115, "estimatedSeconds": 18.1}],
                },
            )
        if path == f"/addresses/{TEST_TN10_ADDRESS}/balance":
            return _json_response(200, {"address": TEST_TN10_ADDRESS, "balance": 500_000_000})
        if path == f"/addresses/{TEST_TN10_ADDRESS}/utxos":
            return _json_response(200, [{"id": 1}, {"id": 2}, {"id": 3}])
        if path == f"/transactions/{TEST_TX_ID}":
            return _json_response(
                200,
                {
                    "transaction_id": TEST_TX_ID,
                    "is_accepted": True,
                    "block_time": 1765441800000,
                    "inputs": [{"previous_outpoint_hash": "00" * 32}],
                    "outputs": [{"amount": 98_500_000}, {"amount": 1_500_000}],
                },
            )
        return _json_response(404, {"detail": "not found"})

    async with L1DataClient(
        transport=httpx.MockTransport(handler),
        retry_backoff_seconds=0.0,
        clock=lambda: FIXED_NOW,
    ) as client:
        net = await client.get_network_status()
        assert net == NetworkStatus(
            network=TN10_NETWORK,
            virtual_daa_score=646408733,
            blue_score=634736706,
            block_count=1425067,
            header_count=1425067,
            difficulty=1439486.75,
            mempool_size=927,
            is_synced=True,
            sampled_at=FIXED_NOW,
        )

        fee = await client.get_fee_estimate()
        assert fee == FeeEstimate(
            priority_feerate_sompi_per_mass=660.0,
            normal_feerate_sompi_per_mass=191.0,
            low_feerate_sompi_per_mass=115.0,
            estimated_tx_fee_sompi=660 * STANDARD_TX_MASS,
            sampled_at=FIXED_NOW,
        )

        addr = await client.get_address_summary(TEST_TN10_ADDRESS)
        assert addr == AddressSummary(
            address=TEST_TN10_ADDRESS,
            balance_sompi=500_000_000,
            utxo_count=3,
            sampled_at=FIXED_NOW,
        )

        tx = await client.get_tx_summary(TEST_TX_ID.upper())
        assert tx == TxSummary(
            tx_id=TEST_TX_ID,
            accepted=True,
            block_time=1765441800000,
            inputs_count=1,
            outputs_count=2,
            total_output_sompi=100_000_000,
            sampled_at=FIXED_NOW,
        )

        with pytest.raises(L1NotFoundError):
            await client.get_tx_summary("ff" * 32)


async def test_l1_data_rejects_mainnet_and_malformed_inputs_before_http() -> None:
    called = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return _json_response(200, {})

    async with L1DataClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ConfigError):
            await client.get_address_summary(TEST_MAINNET_ADDRESS)
        with pytest.raises(ConfigError):
            await client.get_address_summary("kaspatest:invalid")
        with pytest.raises(ConfigError):
            await client.get_tx_summary("not-a-txid")
    assert called == 0


async def test_l1_data_rejects_mainnet_network_status_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return _json_response(
                200,
                {
                    "networkName": "kaspa-mainnet",
                    "virtualDaaScore": "1",
                    "blockCount": "1",
                    "headerCount": "1",
                    "difficulty": 1.0,
                },
            )
        if request.url.path == "/info/virtual-chain-blue-score":
            return _json_response(200, {"blueScore": 1})
        return _json_response(200, {"mempoolSize": "0", "isSynced": True})

    async with L1DataClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(L1DataError, match="non-testnet-10"):
            await client.get_network_status()


async def test_l1_data_bounded_retries_and_strict_models() -> None:
    attempts = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return _json_response(503, {"detail": "temporary"})
        return _json_response(
            200,
            {
                "priorityBucket": {"feerate": 10},
                "normalBuckets": [{"feerate": 5}],
                "lowBuckets": [{"feerate": 1}],
            },
        )

    async with L1DataClient(
        transport=httpx.MockTransport(flaky_handler),
        max_retries=2,
        retry_backoff_seconds=0.0,
        clock=lambda: FIXED_NOW,
    ) as client:
        fee = await client.get_fee_estimate()
        assert fee.priority_feerate_sompi_per_mass == 10.0
    assert attempts == 3

    # Exhausting retries raises L1DataError.
    fail_attempts = 0

    def always_timeout(_: httpx.Request) -> httpx.Response:
        nonlocal fail_attempts
        fail_attempts += 1
        raise httpx.ReadTimeout("timed out")

    async with L1DataClient(
        transport=httpx.MockTransport(always_timeout),
        max_retries=2,
        retry_backoff_seconds=0.0,
    ) as client:
        with pytest.raises(L1DataError):
            await client.get_fee_estimate()
    assert fail_attempts == 3

    # Strict Pydantic models forbid extra fields.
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
            sampled_at=FIXED_NOW,
            unexpected="boom",  # type: ignore[call-arg]
        )
