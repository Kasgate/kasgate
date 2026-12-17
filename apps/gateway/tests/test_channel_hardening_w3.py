"""Wave 3 `channel.sil` hardening: single-input spends, all-zero covenant id and the MAX_FEE_BASE overflow guard.

On-chain parity uses SilverScript `debug_call` (local simulation only: no node, no funds, no broadcast). `debug_call`
cannot reproduce a transaction sighash, so the logic variant drops exactly the `// TXSIG` lines (as the covenants tests
do); every other statement, including CSFS, runs for real. The Python verifiers must refuse the same inputs the script
refuses.
"""

import hashlib
import os
from pathlib import Path
from typing import Any, Final

import kaspa.experimental.silverscript as silverscript
import pytest
from pydantic import ValidationError

from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels import (
    MAX_FEE_BASE_SOMPI,
    SOURCE_SHA256,
    ChannelError,
    ChannelSnapshot,
    VoucherIn,
    VoucherRejected,
    check_voucher,
    close_fee,
    covenant,
    decode_voucher_header,
    expected_script_public_key,
)
from app.channels.voucher import (
    MAX_SCRIPT_INT,
    ZERO_COVENANT_ID,
    ChannelNetwork,
    ChannelParams,
    ChannelState,
    Voucher,
    VoucherError,
    VoucherVerifier,
    voucher_digest,
    voucher_message,
)
from app.covenants import _common as covenants_common
from tests.test_channels import (
    BUYER_PUB,
    BUYER_SECRET,
    CAPACITY,
    COVENANT_ID,
    PRICE,
    FakeNode,
    header,
    params,
    run_open,
    utxo_entry,
)

REPO: Final = Path(__file__).resolve().parents[3]
COPIES: Final = (
    REPO / "apps" / "gateway" / "app" / "channels" / "channel.sil",
    REPO / "packages" / "buyer-sdk" / "kasgate_client" / "channel.sil",
    REPO / "research" / "channels" / "channel.sil",
)
PINNED_SHA256: Final = "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338"
LEGACY_PINNED_SHA256: Final = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
SOURCE: Final = covenant.SOURCE
LOGIC: Final = "\n".join(line for line in SOURCE.splitlines() if "// TXSIG" not in line)
LEGACY_LOGIC: Final = "\n".join(line for line in covenant.LEGACY_SOURCE.splitlines() if "// TXSIG" not in line)

MAX_MINER_FEE: Final = 1_000_000
MIN_OUT: Final = 20_000_000
TIMEOUT_AGE_DAA: Final = 864_000
DUMMY_SIG: Final = bytes(65)
BUYER_SECRET_KEY: Final = os.urandom(32)
SELLER_PUB: Final = public_key_from_secret(os.urandom(32))
BUYER_KEY: Final = public_key_from_secret(BUYER_SECRET_KEY)
TREASURY_SPK: Final = b"\x00\x00\x20" + public_key_from_secret(os.urandom(32)) + b"\xac"
COV: Final = os.urandom(32)
ZERO_COV_STATEMENT: Final = "require(cov_id != byte[32](0x" + "00" * 32 + "));"
SINGLE_INPUT: Final = "require(tx.inputs.length == 1);"
FEE_BASE_STATEMENT: Final = "require(settled <= MAX_FEE_BASE);"
OUT0_SPK: Final = bytes.hex(b"\x20" + SELLER_PUB + b"\xac")
EXTRA_INPUT: Final[dict[str, Any]] = {"utxo_value": 100_000_000_000, "sequence": 0}


def p2pk_script(pubkey: bytes) -> str:
    return (b"\x20" + pubkey + b"\xac").hex()


def raw_digest(network: int, covenant_id: bytes, sequence: int, settled: int) -> bytes:
    """The digest the script computes, WITHOUT the gateway's range guards (so out-of-range inputs can be signed)."""
    tag = hashlib.sha256(b"KasGate-Channel-Voucher-v1").digest()
    message = bytes([network]) + covenant_id + sequence.to_bytes(8, "little") + settled.to_bytes(8, "little")
    return hashlib.sha256(tag + tag + message).digest()


def voucher_sig(sequence: int, settled: int, covenant_id: bytes = COV) -> bytes:
    return sign_schnorr(raw_digest(2, covenant_id, sequence, settled), BUYER_SECRET_KEY, os.urandom(32))


def ctor() -> list[Any]:
    return [BUYER_KEY, SELLER_PUB, TREASURY_SPK, bytes([2]), TIMEOUT_AGE_DAA, MAX_MINER_FEE]


def close_outputs(settled: int, capacity: int, fee_per_mille: int = 10) -> list[dict[str, Any]]:
    # integer ceil, exact for any settled (Python ints never overflow); 10 per mille = channel.sil, 15 = legacy 1.5 %
    fee = max((settled * fee_per_mille + 999) // 1000, MIN_OUT)
    outputs: list[dict[str, Any]] = [
        {"value": settled - fee, "script": OUT0_SPK},
        {"value": fee, "script": TREASURY_SPK[2:].hex()},
    ]
    remainder = capacity - settled
    if remainder - MAX_MINER_FEE >= MIN_OUT:
        outputs.append({"value": remainder - MAX_MINER_FEE, "script": p2pk_script(BUYER_KEY)})
    return outputs


def run(entry: str, args: list[Any], scenario: dict[str, Any], logic: str = LOGIC) -> str | None:
    """None on success, else the failing source statement."""
    result = silverscript.debug_call(logic, entry, args=args, constructor_args=ctor(), tx=scenario)
    if result.success:
        return None
    failure = result.failure
    assert failure is not None and failure.frames
    line = failure.frames[0].line
    assert line is not None
    return logic.splitlines()[line - 1].strip()


def close_scenario(
    settled: int = 60_000_000, capacity: int = 100_000_000_000, fee_per_mille: int = 10
) -> dict[str, Any]:
    return {
        "inputs": [{"utxo_value": capacity, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": close_outputs(settled, capacity, fee_per_mille),
    }


def close_args(settled: int = 60_000_000, sequence: int = 5, covenant_id: bytes = COV) -> list[Any]:
    return [DUMMY_SIG, voucher_sig(sequence, settled, covenant_id), sequence, settled]


def refund_scenario(age: int = TIMEOUT_AGE_DAA) -> dict[str, Any]:
    return {
        "inputs": [{"utxo_value": 100_000_000_000, "covenant_id": COV.hex(), "sequence": age}],
        "outputs": [{"value": 100_000_000_000 - MAX_MINER_FEE, "script": p2pk_script(BUYER_KEY)}],
    }


# --------------------------------------------------------------------------- pins and the three copies


def test_three_copies_are_byte_identical_and_pinned() -> None:
    digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in COPIES}
    assert set(digests.values()) == {PINNED_SHA256}
    assert len({path.read_bytes() for path in COPIES}) == 1
    assert SOURCE_SHA256 == PINNED_SHA256
    assert covenant.LEGACY_SOURCE_SHA256 == LEGACY_PINNED_SHA256
    assert hashlib.sha256(covenant.LEGACY_SOURCE_PATH.read_bytes()).hexdigest() == LEGACY_PINNED_SHA256


def test_on_chain_close_fee_is_100_bps_and_legacy_covenant_keeps_150_bps() -> None:
    """Run the close entrypoint itself: channel.sil takes exactly 1.0 % (with the 0.2 KAS floor), and a channel on the
    earlier covenant still closes only at exactly 1.5 %. Each covenant rejects the other's split."""
    settled = 10_000_000_000  # 100 KAS: 1.0 % = 1 KAS, 1.5 % = 1.5 KAS (both above the floor)
    new_split = close_scenario(settled, fee_per_mille=10)
    legacy_split = close_scenario(settled, fee_per_mille=15)
    assert new_split["outputs"][1]["value"] == 100_000_000
    assert legacy_split["outputs"][1]["value"] == 150_000_000
    assert run("close", close_args(settled=settled), new_split) is None
    assert run("close", close_args(settled=settled), legacy_split, LEGACY_LOGIC) is None
    assert run("close", close_args(settled=settled), legacy_split) == "require(tx.outputs[0].value == settled - fee);"
    assert run("close", close_args(settled=settled), new_split, LEGACY_LOGIC) == (
        "require(tx.outputs[0].value == settled - fee);"
    )
    # the 0.2 KAS floor is unchanged in both
    floor = 1_000_000_000  # 10 KAS: 1.0 % and 1.5 % are both below 0.2 KAS
    assert close_scenario(floor)["outputs"][1]["value"] == MIN_OUT
    assert run("close", close_args(settled=floor), close_scenario(floor)) is None
    assert run("close", close_args(settled=floor), close_scenario(floor, fee_per_mille=15), LEGACY_LOGIC) is None


def test_dispatch_tags_unchanged_by_the_hardening() -> None:
    # The entrypoint signatures are untouched, so the close/refund dispatch tags stay the same.
    assert covenant.CLOSE_DISPATCH_TAG.hex() == "ecabfcc8"
    assert covenant.REFUND_DISPATCH_TAG.hex() == "17a2027b"


def test_source_declares_the_pinned_fee_base_constant() -> None:
    assert MAX_FEE_BASE_SOMPI == 614_891_469_123_651_653 == (MAX_SCRIPT_INT - 999) // 15
    assert f"int constant MAX_FEE_BASE = {MAX_FEE_BASE_SOMPI};" in SOURCE
    assert MAX_FEE_BASE_SOMPI == covenants_common.MAX_FEE_BASE_SOMPI  # the same bound as the wave-2 covenants
    assert MAX_FEE_BASE_SOMPI * 15 + 999 <= MAX_SCRIPT_INT < (MAX_FEE_BASE_SOMPI + 1) * 15 + 999


def test_every_entrypoint_starts_with_the_single_input_check() -> None:
    close_body = SOURCE.split("entry close(", 1)[1].split("{", 1)[1].strip().splitlines()[0].strip()
    refund_body = SOURCE.split("entry refund(", 1)[1].split("{", 1)[1].strip().splitlines()[0].strip()
    assert close_body == SINGLE_INPUT
    assert refund_body == SINGLE_INPUT


# --------------------------------------------------------------------------- on-chain (debug_call)


def test_happy_paths_still_pass_with_a_single_input() -> None:
    assert run("close", close_args(), close_scenario()) is None
    assert run("refund", [DUMMY_SIG], refund_scenario()) is None


def test_close_rejects_a_second_input_vault_first_or_second() -> None:
    scenario = close_scenario()
    aliased = {**scenario, "inputs": [*scenario["inputs"], dict(EXTRA_INPUT)]}  # vault input first
    assert run("close", close_args(), aliased) == SINGLE_INPUT
    swapped = {**scenario, "inputs": [dict(EXTRA_INPUT), *scenario["inputs"]], "active_input_index": 1}  # vault second
    assert run("close", close_args(), swapped) == SINGLE_INPUT
    two_vaults = {
        **scenario,
        "inputs": [*scenario["inputs"], {**scenario["inputs"][0], "covenant_id": os.urandom(32).hex()}],
    }  # two channels closed with one set of outputs
    assert run("close", close_args(), two_vaults) == SINGLE_INPUT


def test_refund_rejects_a_second_input_vault_first_or_second() -> None:
    scenario = refund_scenario()
    aliased = {**scenario, "inputs": [*scenario["inputs"], dict(EXTRA_INPUT)]}
    assert run("refund", [DUMMY_SIG], aliased) == SINGLE_INPUT
    swapped = {**scenario, "inputs": [dict(EXTRA_INPUT), *scenario["inputs"]], "active_input_index": 1}
    assert run("refund", [DUMMY_SIG], swapped) == SINGLE_INPUT
    early = refund_scenario(age=TIMEOUT_AGE_DAA - 1)  # the input-count check runs before the age check
    early = {**early, "inputs": [*early["inputs"], dict(EXTRA_INPUT)]}
    assert run("refund", [DUMMY_SIG], early) == SINGLE_INPUT


def test_close_rejects_zero_and_missing_covenant_id() -> None:
    zero_cov = bytes(32)
    zero_in = {**close_scenario(), "inputs": [{**close_scenario()["inputs"][0], "covenant_id": zero_cov.hex()}]}
    # A voucher validly signed over the zero id is still refused: the zero check runs before CSFS.
    assert run("close", close_args(covenant_id=zero_cov), zero_in) == ZERO_COV_STATEMENT
    missing_in = {**close_scenario(), "inputs": [{"utxo_value": 100_000_000_000, "sequence": 0}]}
    assert run("close", close_args(covenant_id=zero_cov), missing_in) == ZERO_COV_STATEMENT
    # and so is a voucher signed for a real covenant presented on a zero-id input
    assert run("close", close_args(), zero_in) == ZERO_COV_STATEMENT
    assert run("close", close_args(), close_scenario()) is None


def test_refund_never_needs_a_covenant_id() -> None:
    """A refund must never be lockable: it works on an input without (or with a zero) covenant id."""
    scenario = refund_scenario()
    missing = {**scenario, "inputs": [{"utxo_value": 100_000_000_000, "sequence": TIMEOUT_AGE_DAA}]}
    assert run("refund", [DUMMY_SIG], missing) is None
    zero = {**scenario, "inputs": [{**scenario["inputs"][0], "covenant_id": bytes(32).hex()}]}
    assert run("refund", [DUMMY_SIG], zero) is None


def test_settled_at_max_fee_base_passes_and_one_above_is_rejected() -> None:
    top = MAX_FEE_BASE_SOMPI
    assert run("close", close_args(settled=top), close_scenario(top, capacity=top)) is None
    over = top + 1
    assert run("close", close_args(settled=over), close_scenario(over, capacity=over)) == FEE_BASE_STATEMENT
    huge = MAX_SCRIPT_INT
    assert run("close", close_args(settled=huge), close_scenario(huge, capacity=huge)) == FEE_BASE_STATEMENT


# --------------------------------------------------------------------------- Python verifiers


def test_close_fee_boundary() -> None:
    assert close_fee(MAX_FEE_BASE_SOMPI) == (MAX_FEE_BASE_SOMPI * 10 + 999) // 1000
    assert close_fee(MAX_FEE_BASE_SOMPI, 150) == (MAX_FEE_BASE_SOMPI * 15 + 999) // 1000
    for bad in (MAX_FEE_BASE_SOMPI + 1, MAX_SCRIPT_INT, -1):
        with pytest.raises(VoucherError) as err:
            close_fee(bad)
        assert err.value.code == "out_of_range"


def test_voucher_digest_and_message_reject_zero_covenant_and_oversized_settled() -> None:
    assert voucher_digest(ChannelNetwork.TESTNET_10, COV, 1, MAX_FEE_BASE_SOMPI) == raw_digest(
        2, COV, 1, MAX_FEE_BASE_SOMPI
    )
    with pytest.raises(VoucherError) as zero:
        voucher_digest(ChannelNetwork.TESTNET_10, bytes(32), 1, 1)
    assert zero.value.code == "bad_covenant_id"
    with pytest.raises(VoucherError) as over:
        voucher_message(ChannelNetwork.TESTNET_10, COV, 1, MAX_FEE_BASE_SOMPI + 1)
    assert over.value.code == "out_of_range"
    with pytest.raises(VoucherError):
        voucher_message(ChannelNetwork.TESTNET_10, COV, MAX_SCRIPT_INT + 1, 1)


def _channel_params(covenant_id: bytes) -> ChannelParams:
    return ChannelParams(
        network=ChannelNetwork.TESTNET_10,
        covenant_id=covenant_id,
        buyer_pubkey=BUYER_KEY,
        capacity_sompi=MAX_SCRIPT_INT,
        price_sompi=PRICE,
    )


def test_voucher_verifier_rejects_zero_covenant_and_oversized_settled() -> None:
    with pytest.raises(ValidationError):
        _channel_params(bytes(32))
    with pytest.raises(ValidationError):
        Voucher(sequence=1, settled_sompi=MAX_FEE_BASE_SOMPI + 1, signature=bytes(64))
    with pytest.raises(ValidationError):
        ChannelState(highest_sequence=1, settled_sompi=MAX_FEE_BASE_SOMPI + 1)
    channel = _channel_params(COV)
    sig = sign_schnorr(raw_digest(2, COV, 1, MAX_FEE_BASE_SOMPI), BUYER_SECRET_KEY, os.urandom(32))
    voucher = Voucher(sequence=1, settled_sompi=MAX_FEE_BASE_SOMPI, signature=sig)
    state = VoucherVerifier().verify(channel, ChannelState(), voucher)
    assert state.settled_sompi == MAX_FEE_BASE_SOMPI  # the boundary passes


def _snapshot(covenant_id: str, capacity: int = MAX_SCRIPT_INT) -> ChannelSnapshot:
    return ChannelSnapshot(
        covenant_id=covenant_id,
        buyer_pubkey=BUYER_PUB.hex(),
        capacity_sompi=capacity,
        open_daa=1_000_000,
        timeout_daa=TIMEOUT_AGE_DAA,
        last_sequence=0,
        last_settled_sompi=0,
        status="open",
    )


def _voucher_in(covenant_id: str, sequence: int, settled: int) -> VoucherIn:
    sig = sign_schnorr(raw_digest(2, bytes.fromhex(covenant_id), sequence, settled), BUYER_SECRET, os.urandom(32))
    return VoucherIn(covenant_id=covenant_id, sequence=sequence, settled_sompi=settled, sig=sig.hex())


def test_check_voucher_refuses_the_zero_covenant_id() -> None:
    zero = ZERO_COVENANT_ID.hex()
    with pytest.raises(VoucherRejected) as err:
        check_voucher(_snapshot(zero), _voucher_in(zero, 1, PRICE), PRICE, current_daa=1_000_100)
    assert err.value.code == "covenant_mismatch"
    with pytest.raises(VoucherRejected) as other:  # a zero-id voucher against a real channel is also a mismatch
        check_voucher(_snapshot(COVENANT_ID), _voucher_in(zero, 1, PRICE), PRICE, current_daa=1_000_100)
    assert other.value.code == "covenant_mismatch"


def test_voucher_in_refuses_settled_above_max_fee_base() -> None:
    with pytest.raises(ValidationError):
        VoucherIn(covenant_id=COVENANT_ID, sequence=1, settled_sompi=MAX_FEE_BASE_SOMPI + 1, sig="00" * 64)
    with pytest.raises(ChannelError) as err:  # and the header decoder maps it to the public error code
        decode_voucher_header(
            header(
                {"covenant_id": COVENANT_ID, "sequence": 1, "settled_sompi": MAX_FEE_BASE_SOMPI + 1, "sig": "00" * 64}
            )
        )
    assert err.value.code == "bad_voucher_encoding"


def test_check_voucher_over_capacity_when_the_next_settled_exceeds_the_fee_base() -> None:
    top = MAX_FEE_BASE_SOMPI
    snap = _snapshot(COVENANT_ID).model_copy(update={"last_sequence": 3, "last_settled_sompi": top})
    voucher = VoucherIn.model_construct(covenant_id=COVENANT_ID, sequence=4, settled_sompi=top + 5, sig="00" * 64)
    with pytest.raises(VoucherRejected) as err:
        check_voucher(snap, voucher, 5, current_daa=1_000_100)
    assert err.value.code == "over_capacity"  # never reaches close_fee (which would raise VoucherError)


async def test_verify_open_refuses_an_all_zero_covenant_id() -> None:
    spk = expected_script_public_key(params(), BUYER_PUB)
    entry = utxo_entry(spk.hex(), amount=CAPACITY, covenant_id="00" * 32)
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[entry]]))
    assert (err.value.code, err.value.http_status) == ("no_covenant_id", 422)
