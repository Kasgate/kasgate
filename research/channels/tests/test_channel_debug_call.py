"""channel.sil exercised via SilverScript debug_call. Local only: no node, no funds, no broadcast."""

import json
from pathlib import Path
from typing import Any

import pytest

from app.channels import ChannelNetwork, close_fee
from channel_harness import (
    CAPACITY,
    MAX_MINER_FEE,
    TIMEOUT_AGE_DAA,
    ChannelFixture,
    out_script,
    p2pk_spk,
)

VECTORS = json.loads(Path(__file__).parents[1].joinpath("vectors.json").read_text(encoding="utf-8"))
OUT0 = "require(tx.outputs[0].value == settled - fee);"
OUT0_SPK = "require(tx.outputs[0].scriptPubKey == byte[](seller_spk));"
OUT1 = "require(tx.outputs[1].value == fee);"
OUT1_SPK = "require(tx.outputs[1].scriptPubKey == treasury_spk);"
CSFS = "require(checkMsgSig(voucher_sig, sha256(msg), buyer));"
SETTLED = 60_000_000


def test_happy_close_three_outputs() -> None:
    assert ChannelFixture().close().success


def test_happy_close_two_outputs_when_remainder_is_dust() -> None:
    capacity = SETTLED + MAX_MINER_FEE + 19_999_999  # remainder - max_miner_fee < MIN_OUT -> no change output
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED, capacity=capacity)
    assert len(outputs) == 2
    assert fixture.close(capacity=capacity, outputs=outputs).success
    # a third (dust) output is rejected in that mode
    outputs.append({"value": 5_000_000, "script": out_script(p2pk_spk(fixture.buyer))})
    assert fixture.close(capacity=capacity, outputs=outputs).failing_statement == "require(tx.outputs.length == 2);"


def test_fee_ceil_edge_exact_and_one_sompi_under() -> None:
    settled = 1_333_333_334  # 15/1000 ceil = 20_000_001 > floor
    fixture = ChannelFixture()
    assert close_fee(settled) == 20_000_001
    assert fixture.close(settled=settled).success
    under = fixture.good_outputs(settled)
    under[1]["value"] = 20_000_000
    under[0]["value"] = settled - 20_000_000
    assert fixture.close(settled=settled, outputs=under).failing_statement == OUT0


@pytest.mark.parametrize("settled", [1_333_333_333, 20_000_000 + 20_000_000])
def test_fee_floor_edge_accepts(settled: int) -> None:
    assert close_fee(settled) == 20_000_000
    assert ChannelFixture().close(settled=settled).success


def test_fee_underpaid_by_one_sompi_rejected() -> None:
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED)
    outputs[1]["value"] -= 1  # treasury short by 1 sompi; seller payout unchanged
    assert fixture.close(outputs=outputs).failing_statement == OUT1
    outputs = fixture.good_outputs(SETTLED)
    outputs[0]["value"] += 1  # seller takes the missing sompi from the fee
    outputs[1]["value"] -= 1
    assert fixture.close(outputs=outputs).failing_statement == OUT0


def test_missing_output_1_rejected() -> None:
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED)
    assert fixture.close(outputs=[outputs[0]]).failing_statement == OUT1
    assert fixture.close(outputs=[outputs[0], outputs[2]]).failing_statement == OUT1  # change in the treasury slot


def test_wrong_treasury_script_rejected() -> None:
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED)
    outputs[1]["script"] = out_script(p2pk_spk(bytes(range(1, 33))))
    assert fixture.close(outputs=outputs).failing_statement == OUT1_SPK


def test_wrong_seller_or_change_script_rejected() -> None:
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED)
    outputs[0]["script"] = out_script(p2pk_spk(bytes(range(1, 33))))
    assert fixture.close(outputs=outputs).failing_statement == OUT0_SPK
    outputs = fixture.good_outputs(SETTLED)
    outputs[2]["script"] = out_script(p2pk_spk(bytes(range(1, 33))))
    assert (
        fixture.close(outputs=outputs).failing_statement == "require(tx.outputs[2].scriptPubKey == byte[](buyer_spk));"
    )


def test_buyer_change_shortfall_rejected() -> None:
    fixture = ChannelFixture()
    outputs = fixture.good_outputs(SETTLED)
    outputs[2]["value"] -= 1
    assert (
        fixture.close(outputs=outputs).failing_statement == "require(tx.outputs[2].value >= remainder - max_miner_fee);"
    )


def test_seller_payout_below_min_output_rejected() -> None:
    assert ChannelFixture().close(settled=39_999_999).failing_statement == "require(settled - fee >= MIN_OUT);"
    assert ChannelFixture().close(settled=40_000_000).success


def test_settled_above_capacity_rejected() -> None:
    fixture = ChannelFixture()
    assert fixture.close(settled=CAPACITY + 1, capacity=CAPACITY).failing_statement == "require(settled <= capacity);"


@pytest.mark.parametrize(
    "case",
    ["wrong_key", "foreign_tag", "foreign_network", "foreign_covenant", "other_sequence", "other_settled"],
)
def test_bad_or_foreign_voucher_rejected(case: str) -> None:
    fixture = ChannelFixture()
    table: dict[str, dict[str, Any]] = {
        "wrong_key": {"secret": bytes(range(1, 33))},
        "foreign_tag": {"tag": "Other-Protocol-Voucher-v1"},
        "foreign_network": {"network": ChannelNetwork.MAINNET},
        "foreign_covenant": {"covenant_id": bytes(32)},
        "other_sequence": {},
        "other_settled": {},
    }
    kwargs = table[case]
    sequence = 6 if case == "other_sequence" else 5
    settled = SETTLED + 1 if case == "other_settled" else SETTLED
    signature = fixture.voucher_sig(5, SETTLED, **kwargs)
    outcome = fixture.close(sequence=sequence, settled=settled, signature=signature)
    assert outcome.failing_statement == CSFS


def test_cross_vector_digest_is_accepted_by_on_chain_csfs() -> None:
    signed = VECTORS["signed"]
    fixture = ChannelFixture(covenant_id=bytes.fromhex(signed["covenant_id"]))
    ctor = [
        bytes.fromhex(signed["buyer_pubkey"]),
        fixture.seller,
        fixture.treasury_spk,
        bytes([signed["network"]]),
        TIMEOUT_AGE_DAA,
        MAX_MINER_FEE,
    ]
    from channel_harness import SOURCE_LOGIC, _run

    scenario: dict[str, Any] = {
        "inputs": [{"utxo_value": CAPACITY, "covenant_id": signed["covenant_id"], "sequence": 0}],
        "outputs": fixture.good_outputs(signed["settled_sompi"])[:2]
        + [
            {
                "value": CAPACITY - signed["settled_sompi"] - MAX_MINER_FEE,
                "script": out_script(p2pk_spk(bytes.fromhex(signed["buyer_pubkey"]))),
            }
        ],
    }
    args = [bytes(65), bytes.fromhex(signed["signature"]), signed["sequence"], signed["settled_sompi"]]
    assert _run(SOURCE_LOGIC, "close", args, ctor, scenario).success
    args[2] += 1  # a different sequence changes the digest: on-chain CSFS must reject
    assert _run(SOURCE_LOGIC, "close", args, ctor, scenario).failing_statement == CSFS


def test_refund_before_timeout_rejected_after_accepted() -> None:
    fixture = ChannelFixture()
    assert fixture.refund(input_age=0).failing_statement == "require(this.ageDaa >= timeout_age_daa);"
    assert fixture.refund(input_age=TIMEOUT_AGE_DAA - 1).failing_statement == "require(this.ageDaa >= timeout_age_daa);"
    assert fixture.refund(input_age=TIMEOUT_AGE_DAA).success
    assert fixture.refund(input_age=TIMEOUT_AGE_DAA + 10_000).success


def test_tx_signature_checks_are_live_in_full_source() -> None:
    """With the real contract a dummy tx signature fails at checkSig (debug_call cannot reproduce the sighash)."""
    fixture = ChannelFixture()
    close = fixture.close(full_source=True)
    assert close.failing_statement is not None and close.failing_statement.startswith("require(checkSig(seller_sig")
    refund = fixture.refund(input_age=TIMEOUT_AGE_DAA, full_source=True)
    assert refund.failing_statement is not None and refund.failing_statement.startswith("require(checkSig(buyer_sig")
