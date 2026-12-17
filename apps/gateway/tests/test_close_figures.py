"""Exact-sompi vectors for channel-close payout figures (KasRelay P3 a3)."""

import pytest
from pydantic import ValidationError

from app.channels import CloseFigures, check_close_outputs, closable, close_fee, close_figures
from app.channels.voucher import MAX_FEE_BASE_SOMPI, MAX_SCRIPT_INT, VoucherError

# Accepted live TN10 close bb63b4e3…5995 (channel 83ae7d7b…, settled 0.18 KAS at the 0.2 KAS fee floor).
BB63_SETTLED = 180_000_000
BB63_MERCHANT = 160_000_000
BB63_TREASURY = 20_000_000


def test_close_figures_match_close_fee_and_sum_to_settled() -> None:
    for settled in (
        40_000_000,
        40_000_001,
        60_000_000,
        180_000_000,
        1_333_333_333,
        1_333_333_334,
        2_000_000_000,
    ):
        figures = close_figures(settled)
        fee = close_fee(settled)
        assert figures.close_fee_sompi == figures.treasury_output_sompi == fee
        assert figures.merchant_output_sompi == settled - fee
        assert figures.merchant_output_sompi + figures.treasury_output_sompi == settled
        assert figures.settled_sompi == settled
        assert closable(settled)


def test_twenty_million_minimum_crossover() -> None:
    """Last settled amount still on the 0.2 KAS floor at 1.0 %; one sompi more is ceil(20_000_000.01)."""
    assert close_fee(2_000_000_000) == 20_000_000
    below = close_figures(2_000_000_000)
    assert below.close_fee_sompi == below.treasury_output_sompi == 20_000_000
    assert below.merchant_output_sompi == 1_980_000_000
    above = close_figures(2_000_000_001)
    assert above.close_fee_sompi == above.treasury_output_sompi == 20_000_001
    assert above.merchant_output_sompi == 1_980_000_000


def test_legacy_150_bps_crossover_is_unchanged() -> None:
    """A channel opened on the earlier 1.5 % covenant keeps its 1.5 % close split."""
    below = close_figures(1_333_333_333, 150)
    assert below.close_fee_sompi == below.treasury_output_sompi == 20_000_000
    above = close_figures(1_333_333_334, 150)
    assert above.close_fee_sompi == above.treasury_output_sompi == 20_000_001
    assert above.merchant_output_sompi == 1_313_333_333
    assert above.close_fee_bps == 150
    assert check_close_outputs(1_333_333_334, 1_313_333_333, 20_000_001, 150) == above
    with pytest.raises(VoucherError):  # the 1.0 % split is not a legal close of a 1.5 % channel
        check_close_outputs(3_000_000_000, 2_970_000_000, 30_000_000, 150)


def test_ceil_rounding_is_exact_integer_sompi() -> None:
    # 2_000_000_001 * 10 / 1000 = 20_000_000.01 -> 20_000_001
    assert close_figures(2_000_000_001).close_fee_sompi == 20_000_001
    # 2_000_000_100 * 10 / 1000 = 20_000_001 exactly; one sompi more ceils to 20_000_002
    assert close_fee(2_000_000_100) == 20_000_001
    figures = close_figures(2_000_000_101)
    assert figures.close_fee_sompi == figures.treasury_output_sompi == 20_000_002
    assert figures.merchant_output_sompi == 2_000_000_101 - 20_000_002


def test_closable_boundary_is_point_four_kas() -> None:
    assert not closable(39_999_999)
    assert closable(40_000_000)
    edge = close_figures(40_000_000)
    assert edge.merchant_output_sompi == 20_000_000
    assert edge.treasury_output_sompi == 20_000_000
    with pytest.raises(VoucherError) as err:
        close_figures(39_999_999)
    assert err.value.code == "close_infeasible"
    with pytest.raises(VoucherError) as zero:
        close_figures(0)
    assert zero.value.code == "close_infeasible"


def test_one_sompi_underpay_of_either_output_is_rejected() -> None:
    assert check_close_outputs(180_000_000, 160_000_000, 20_000_000).merchant_output_sompi == 160_000_000
    with pytest.raises(VoucherError) as merchant:
        check_close_outputs(180_000_000, 159_999_999, 20_000_000)
    assert merchant.value.code == "close_output_mismatch"
    with pytest.raises(VoucherError) as treasury:
        check_close_outputs(180_000_000, 160_000_000, 19_999_999)
    assert treasury.value.code == "close_output_mismatch"
    with pytest.raises(VoucherError) as edge:
        check_close_outputs(40_000_000, 19_999_999, 20_000_000)
    assert edge.value.code == "close_output_mismatch"
    with pytest.raises(VoucherError) as not_closable:
        check_close_outputs(39_999_999, 19_999_999, 20_000_000)
    assert not_closable.value.code == "close_infeasible"


def test_live_tn10_close_bb63b4e3_figures() -> None:
    """Accepted live close bb63b4e3…5995: settled 180M, merchant 160M, treasury 20M."""
    figures = close_figures(BB63_SETTLED)
    assert figures.merchant_output_sompi == BB63_MERCHANT
    assert figures.treasury_output_sompi == figures.close_fee_sompi == BB63_TREASURY
    assert check_close_outputs(BB63_SETTLED, BB63_MERCHANT, BB63_TREASURY) == figures


def test_out_of_range_settled_matches_close_fee() -> None:
    with pytest.raises(VoucherError) as lo:
        close_figures(-1)
    assert lo.value.code == "out_of_range"
    with pytest.raises(VoucherError) as hi:
        close_figures(2**63)
    assert hi.value.code == "out_of_range"


def test_close_figures_model_rejects_a_mismatched_split() -> None:
    with pytest.raises(ValidationError):
        CloseFigures(
            settled_sompi=180_000_000,
            close_fee_sompi=20_000_000,
            merchant_output_sompi=159_999_999,
            treasury_output_sompi=20_000_000,
        )


def test_max_fee_base_settled_is_exact_integer_fee() -> None:
    """MAX_FEE_BASE is the largest legal settled amount (channel.sil int64 guard); integer ceil is exact."""
    settled = MAX_FEE_BASE_SOMPI
    fee = (settled * 10 + 999) // 1000
    assert settled == (2**63 - 1 - 999) // 15
    assert fee == 6_148_914_691_236_517
    assert close_fee(settled, 150) == 9_223_372_036_854_775
    assert close_fee(settled) == fee
    figures = close_figures(settled)
    assert figures.settled_sompi == settled
    assert figures.close_fee_sompi == figures.treasury_output_sompi == fee
    assert figures.merchant_output_sompi == settled - fee
    assert check_close_outputs(settled, settled - fee, fee) == figures


def test_close_figures_model_rejects_settled_above_max_fee_base() -> None:
    for too_big in (MAX_FEE_BASE_SOMPI + 1, MAX_SCRIPT_INT):
        with pytest.raises(VoucherError):  # the helper refuses what the covenant would (int64 overflow guard)
            close_figures(too_big)
    with pytest.raises(ValidationError) as err:
        CloseFigures(
            settled_sompi=MAX_FEE_BASE_SOMPI + 1,
            close_fee_sompi=20_000_000,
            merchant_output_sompi=20_000_000,
            treasury_output_sompi=20_000_000,
        )
    assert err.value.errors()[0]["loc"] == ("settled_sompi",)
    assert err.value.errors()[0]["type"] == "less_than_equal"
    # The inclusive upper bound itself is accepted when the split matches close_fee.
    legal = close_figures(MAX_FEE_BASE_SOMPI)
    assert CloseFigures.model_validate(legal.model_dump()) == legal


def test_non_int_settled_is_out_of_range() -> None:
    """bool is a subclass of int; floats would pass a numeric range check. Both must be rejected."""
    for value in (True, False, 1.5, "40"):
        with pytest.raises(VoucherError) as fee:
            close_fee(value)  # type: ignore[arg-type]
        assert fee.value.code == "out_of_range"
        with pytest.raises(VoucherError) as figures:
            close_figures(value)  # type: ignore[arg-type]
        assert figures.value.code == "out_of_range"
