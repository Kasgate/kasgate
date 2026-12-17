"""KasRelay P3 c3: params and verifier tests for channel_price_sompi; confirm close fee, capacity,
closable threshold, and TN10/mainnet guards and template sha are unchanged. Tests only."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from pydantic import ValidationError

from app.bip340 import sign_schnorr
from app.channels import (
    MIN_CAPACITY_SOMPI,
    SOURCE_SHA256,
    ChannelSnapshot,
    VoucherIn,
    assert_channels_allowed,
    channel_params,
    check_voucher,
    closable,
    close_fee,
    close_figures,
    covenant,
    expected_script_public_key,
)
from app.channels.errors import ChannelError, VoucherRejected
from app.channels.voucher import MAX_FEE_BASE_SOMPI, MAX_SCRIPT_INT, ChannelNetwork, VoucherError, voucher_digest
from app.schemas import MIN_CHANNEL_PRICE_SOMPI, EndpointCreate, EndpointUpdate
from tests.test_channels import (
    BUYER_PUB,
    BUYER_SECRET,
    CAPACITY,
    COVENANT_ID,
    MERCHANT_ADDRESS,
    Endpoint,
    FakeNode,
    Settings,
    run_open,
    utxo_entry,
)

PINNED_SHA = "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338"
ON_CHAIN_PRICE = 60_000_000  # 0.6 KAS on-chain minimum
CHANNEL_INCREMENT = 1_000_000  # 0.01 KAS, legal only as a channel increment


def _endpoint_create(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "RPC",
        "upstream_url": "https://rpc.example.com",
        "price_sompi": ON_CHAIN_PRICE,
    }
    data.update(overrides)
    return data


def _snapshot(last_sequence: int, last_settled: int) -> ChannelSnapshot:
    return ChannelSnapshot(
        covenant_id=COVENANT_ID,
        buyer_pubkey=BUYER_PUB.hex(),
        capacity_sompi=CAPACITY,
        open_daa=1_000_000,
        timeout_daa=864_000,
        last_sequence=last_sequence,
        last_settled_sompi=last_settled,
        status="open",
    )


def _voucher(sequence: int, settled: int) -> VoucherIn:
    digest = voucher_digest(ChannelNetwork.TESTNET_10, bytes.fromhex(COVENANT_ID), sequence, settled)
    sig = sign_schnorr(digest, BUYER_SECRET, bytes(32)).hex()
    return VoucherIn(covenant_id=COVENANT_ID, sequence=sequence, settled_sompi=settled, sig=sig)


# --- item 1: close_fee boundaries -----------------------------------------------------------------------------------


def test_close_fee_crossover_and_max_script_int() -> None:
    assert close_fee(1_999_999_999) == 20_000_000  # 1.0 %: ceil(19_999_999.99) -> floor applies
    assert close_fee(2_000_000_001) == 20_000_001  # ceil(20_000_000.01)
    assert MAX_SCRIPT_INT == 2**63 - 1
    assert MAX_FEE_BASE_SOMPI == 614_891_469_123_651_653 == (MAX_SCRIPT_INT - 999) // 15  # == channel.sil MAX_FEE_BASE
    assert close_fee(MAX_FEE_BASE_SOMPI) == 6148914691236517  # integer ceil, not float
    for too_big in (MAX_FEE_BASE_SOMPI + 1, MAX_SCRIPT_INT):  # settled * 15 + 999 would overflow int64 in the script
        with pytest.raises(VoucherError) as err:
            close_fee(too_big)
        assert err.value.code == "out_of_range"
    for settled, fee in ((1_999_999_999, 20_000_000), (2_000_000_001, 20_000_001)):
        figures = close_figures(settled)
        assert figures.close_fee_sompi == figures.treasury_output_sompi == fee
        assert figures.merchant_output_sompi == settled - fee
    top = close_figures(MAX_FEE_BASE_SOMPI)
    assert top.treasury_output_sompi == 6148914691236517
    assert top.merchant_output_sompi == MAX_FEE_BASE_SOMPI - 6148914691236517


# --- item 2: min capacity 5 KAS -------------------------------------------------------------------------------------


async def test_min_capacity_is_five_kas_inclusive() -> None:
    assert MIN_CAPACITY_SOMPI == 500_000_000
    assert channel_params(Endpoint(), MERCHANT_ADDRESS, Settings()).min_capacity_sompi == 500_000_000
    spk = expected_script_public_key(channel_params(Endpoint(), MERCHANT_ADDRESS, Settings()), BUYER_PUB).hex()
    verified, _ = await run_open(FakeNode([[utxo_entry(spk, amount=500_000_000)]]), capacity_sompi=500_000_000)
    assert verified.capacity_sompi == 500_000_000
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[]]), capacity_sompi=499_999_999)
    assert (err.value.code, err.value.http_status) == ("below_min_capacity", 422)


# --- item 3: closable at settled >= 0.4 KAS, merchant output >= 0.2 KAS ---------------------------------------------


def test_closable_from_point_four_kas_with_merchant_output_at_least_point_two() -> None:
    assert not closable(39_999_999)
    assert closable(40_000_000)
    edge = close_figures(40_000_000)
    assert edge.merchant_output_sompi == 20_000_000
    for settled in (40_000_001, 100_000_000, 1_333_333_333, 1_333_333_334, MAX_FEE_BASE_SOMPI):
        assert closable(settled)
        assert close_figures(settled).merchant_output_sompi >= 20_000_000


def test_verifier_accepts_vouchers_below_closable_threshold() -> None:
    """Settled may stay below 0.4 KAS until close; the accepted voucher is simply not closable yet."""
    accepted = check_voucher(_snapshot(0, 0), _voucher(1, CHANNEL_INCREMENT), CHANNEL_INCREMENT, current_daa=1_000_100)
    assert accepted.settled_sompi == CHANNEL_INCREMENT
    assert accepted.closable is False


# --- item 4: channel_price_sompi validation and verifier behaviour --------------------------------------------------


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (MIN_CHANNEL_PRICE_SOMPI, True),
        (ON_CHAIN_PRICE, True),
        (1, False),
        (CHANNEL_INCREMENT, False),
        (MIN_CHANNEL_PRICE_SOMPI - 1, False),
        (0, False),
        (-1, False),
        (ON_CHAIN_PRICE + 1, False),
        (2**63, False),
        (1.5, False),
        (float(MIN_CHANNEL_PRICE_SOMPI), False),
        (str(MIN_CHANNEL_PRICE_SOMPI), False),
        (True, False),
    ],
    ids=[
        "floor",
        "equal-price",
        "one",
        "cheap",
        "below-floor",
        "zero",
        "negative",
        "above-price",
        "above-int64",
        "fractional-float",
        "integral-float",
        "numeric-string",
        "bool",
    ],
)
def test_endpoint_create_channel_price_validation(value: object, ok: bool) -> None:
    if ok:
        assert EndpointCreate.model_validate(_endpoint_create(channel_price_sompi=value)).channel_price_sompi == value
    else:
        with pytest.raises(ValidationError):
            EndpointCreate.model_validate(_endpoint_create(channel_price_sompi=value))


def test_params_price_is_effective_increment() -> None:
    assert channel_params(
        Endpoint(channel_price_sompi=CHANNEL_INCREMENT), MERCHANT_ADDRESS, Settings()
    ).price_sompi == (CHANNEL_INCREMENT)
    assert channel_params(Endpoint(channel_price_sompi=1), MERCHANT_ADDRESS, Settings()).price_sompi == 1
    assert channel_params(Endpoint(channel_price_sompi=None), MERCHANT_ADDRESS, Settings()).price_sompi == (
        Endpoint().price_sompi
    )


def test_update_schema_accepts_null_clear_and_the_floor() -> None:
    assert EndpointUpdate.model_validate({"channel_price_sompi": None}).channel_price_sompi is None
    floor = EndpointUpdate.model_validate({"channel_price_sompi": MIN_CHANNEL_PRICE_SOMPI})
    assert floor.channel_price_sompi == MIN_CHANNEL_PRICE_SOMPI
    for bad in (0, 1, MIN_CHANNEL_PRICE_SOMPI - 1, str(MIN_CHANNEL_PRICE_SOMPI), float(MIN_CHANNEL_PRICE_SOMPI), True):
        with pytest.raises(ValidationError):
            EndpointUpdate.model_validate({"channel_price_sompi": bad})


def test_verifier_uses_snapshotted_channel_increment() -> None:
    """check_voucher requires settled == last_settled + increment, where increment is the snapshotted channel price."""
    snap = _snapshot(3, 3 * CHANNEL_INCREMENT)
    accepted = check_voucher(snap, _voucher(4, 4 * CHANNEL_INCREMENT), CHANNEL_INCREMENT, current_daa=1_000_100)
    assert (accepted.sequence, accepted.settled_sompi, accepted.closable) == (4, 4 * CHANNEL_INCREMENT, False)
    for wrong in (3 * CHANNEL_INCREMENT + ON_CHAIN_PRICE, 4 * CHANNEL_INCREMENT + 1, 4 * CHANNEL_INCREMENT - 1):
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snap, _voucher(4, wrong), CHANNEL_INCREMENT, current_daa=1_000_100)
        assert err.value.code == "bad_amount"
    # One-sompi increment is legal.
    one = check_voucher(_snapshot(0, 0), _voucher(1, 1), 1, current_daa=1_000_100)
    assert one.settled_sompi == 1 and one.closable is False


def test_verifier_sequence_must_advance_by_one_with_small_increment() -> None:
    snap = _snapshot(3, 3 * CHANNEL_INCREMENT)
    for seq in (3, 5):
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snap, _voucher(seq, seq * CHANNEL_INCREMENT), CHANNEL_INCREMENT, current_daa=1_000_100)
        assert err.value.code == "bad_sequence"


# --- item 5: TN10/mainnet guards and template sha unchanged ---------------------------------------------------------


def test_tn10_mainnet_guards_and_template_sha_unchanged() -> None:
    assert SOURCE_SHA256 == PINNED_SHA
    assert hashlib.sha256(covenant.SOURCE_PATH.read_bytes()).hexdigest() == PINNED_SHA
    out = channel_params(Endpoint(channel_price_sompi=CHANNEL_INCREMENT), MERCHANT_ADDRESS, Settings())
    assert out.network == "testnet-10"
    assert out.source_sha256 == PINNED_SHA
    assert_channels_allowed(Settings())
    with pytest.raises(RuntimeError, match="testnet-10 only"):
        assert_channels_allowed(Settings(kaspa_network="kaspa:mainnet"))
    with pytest.raises(RuntimeError, match="KASGATE_TREASURY_ADDRESS"):
        assert_channels_allowed(Settings(kasgate_treasury_address="kaspa:qqq"))
    for settings in (Settings(kaspa_network="kaspa:mainnet"), Settings(channels_enabled=False)):
        with pytest.raises(ChannelError) as err:
            channel_params(Endpoint(channel_price_sompi=CHANNEL_INCREMENT), MERCHANT_ADDRESS, settings)
        assert (err.value.code, err.value.http_status) == ("channels_disabled", 404)
