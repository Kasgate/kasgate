"""KasGate covenants v2 (KCOS-17, TN10 only): pins, compilation, P2SH, Python verifiers and on-chain parity.

On-chain parity uses SilverScript `debug_call` (local simulation only: no node, no funds, no broadcast). debug_call
cannot reproduce the synthetic sighash, so the "logic" sources drop the `// TXSIG` transaction-signature lines (as the
channel research harness does) and exercise every other require, including the CSFS `checkMsgSig` digests built here.
"""

import dataclasses
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import kaspa.experimental.silverscript as silverscript
import pytest
from kaspa import Address, PrivateKey
from pydantic import ValidationError

from app.bip340 import public_key_from_secret, sign_schnorr
from app.covenants import (
    CLOSE_CUTOFF_BUFFER_DAA,
    MAX_AGE_DAA,
    MAX_FEE_BASE_SOMPI,
    MAX_MINER_FEE_SOMPI,
    MIN_OUT,
    MIN_STAKE_SOMPI,
    MIN_STREAMING_TIMEOUT_AGE_DAA,
    MIN_UNBOND_AGE_DAA,
    MIN_VOUCHER_EXPIRY_AGE_DAA,
    NETWORK_BYTE,
    UNBOND_AGE_DAA,
    CovenantError,
    _common,
    accepting_until_age,
    batch_voucher_digest,
    close_cutoff_reached,
    covenant_fee,
    equivocation_digest,
    get_covenant_params,
    redemption_digest,
    refund_allowed,
    settlement_figures,
    staking,
    staking_vault_address,
    streaming,
    streaming_vault_address,
    transfer_digest,
    validate_slash_spk,
    validate_staking_unbond_age,
    validate_streaming_timeout,
    validate_vault_ages,
    validate_voucher_expiry,
    verify_equivocation_proof,
    verify_streaming_batch_voucher,
    verify_voucher_redemption,
    verify_voucher_transfer,
    voucher,
    voucher_address,
)
from app.covenants.staking import (
    MIN_STAKE_FUNDING_SOMPI,
    STATE_ACTIVE,
    STATE_UNBONDING,
    complete_unbond_allowed,
    initiate_unbond_min_output,
    sign_epoch_payload,
    slash_min_output,
)
from app.covenants.streaming import coop_close_figures, refund_min_output, sign_streaming_batch_voucher
from app.covenants.voucher import sign_voucher_redemption, sign_voucher_transfer

TREASURY = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
BUYER_SECRET = bytes.fromhex("11" * 32)
SELLER_SECRET = bytes.fromhex("22" * 32)
OTHER_SECRET = bytes.fromhex("33" * 32)
SUB_SECRET = bytes.fromhex("44" * 32)
BUYER = public_key_from_secret(BUYER_SECRET)
SELLER = public_key_from_secret(SELLER_SECRET)
OTHER = public_key_from_secret(OTHER_SECRET)
SUB = public_key_from_secret(SUB_SECRET)
COV = hashlib.sha256(b"covenant-id").digest()
COV2 = hashlib.sha256(b"other-covenant-id").digest()
EPOCH = hashlib.sha256(b"epoch-42").digest()
PAYLOAD_A = hashlib.sha256(b"answer-a").digest()
PAYLOAD_B = hashlib.sha256(b"answer-b").digest()
CAPACITY = 100_000_000_000  # 1000 KAS
SETTLED = 60_000_000
DUMMY_TX_SIG = bytes(65)
NOT_ON_CURVE = (5).to_bytes(32, "big")  # x = 5 has no secp256k1 point (x^3 + 7 is a non-residue)


def _xonly_ok(key: bytes) -> bool:
    try:
        _common.require_xonly_pubkey("k", key)
    except CovenantError:
        return False
    return True


assert not _xonly_ok(NOT_ON_CURVE)

EXPECTED_SHA256 = {
    streaming: "26a1770f8b69b3e5d3d56fc381dde1049f34034263db624f35a0fbdc2ad06c3a",
    staking: "50930588abf0d1dc9954075f43a34a3645fd2ac08af303a863e236cd67369f3a",
    voucher: "a123d0a5bd1269e37a85d1fc965191708885113c31b0ba49a62cfb1840d2273a",
}
EXPECTED_TAGS = {
    streaming: {"batch_close": "b7c1c244", "coop_close": "40e42997", "refund": "17a2027b"},
    staking: {"complete_unbond": "2f89f52f", "initiate_unbond": "a7245ce3", "slash": "1f7136c5"},
    voucher: {"redeem": "699e356e", "redeem_delegated": "0e3c104e", "refund": "17a2027b"},
}
MODULES = [streaming, staking, voucher]


def treasury_spk() -> bytes:
    return _common.tn10_script_public_key(TREASURY)


def out_script(spk: bytes) -> str:
    """debug_call output `script` is the script without the 2-byte version prefix."""
    return spk[2:].hex()


def logic_source(module: Any) -> str:
    return "\n".join(line for line in module.SOURCE.splitlines() if "// TXSIG" not in line)


def run(module: Any, entry: str, args: list[Any], ctor: list[Any], scenario: dict[str, Any]) -> str | None:
    """None on success, else the failing source statement."""
    source = logic_source(module)
    result = silverscript.debug_call(source, entry, args=args, constructor_args=ctor, tx=scenario)
    if result.success:
        return None
    failure = result.failure
    assert failure is not None and failure.frames
    line = failure.frames[0].line
    assert line is not None
    return source.splitlines()[line - 1].strip()


def p2pk(pubkey: bytes) -> bytes:
    return _common.p2pk_script_public_key(pubkey)


def close_outputs(amount: int, payee: bytes, change_to: bytes, capacity: int = CAPACITY) -> list[dict[str, Any]]:
    figures = settlement_figures(amount, capacity, MAX_MINER_FEE_SOMPI)
    outputs: list[dict[str, Any]] = [
        {"value": figures.seller_out_sompi, "script": out_script(p2pk(payee))},
        {"value": figures.treasury_out_sompi, "script": out_script(treasury_spk())},
    ]
    if figures.change_min_sompi is not None:
        outputs.append({"value": figures.change_min_sompi, "script": out_script(p2pk(change_to))})
    return outputs


# --------------------------------------------------------------------------- pins / compile / params


@pytest.mark.parametrize("module", MODULES)
def test_source_sha256_pinned(module: Any) -> None:
    assert EXPECTED_SHA256[module] == module.SOURCE_SHA256
    assert hashlib.sha256(module.SOURCE_PATH.read_bytes()).hexdigest() == EXPECTED_SHA256[module]


@pytest.mark.parametrize("module", MODULES)
def test_tampered_source_is_refused(module: Any, tmp_path: Path) -> None:
    tampered = tmp_path / module.SOURCE_PATH.name
    tampered.write_bytes(module.SOURCE_PATH.read_bytes() + b"\n")
    with pytest.raises(RuntimeError, match="does not match the pinned"):
        _common.load_pinned_source(tampered, module.SOURCE_SHA256)


@pytest.mark.parametrize("module", MODULES)
def test_dispatch_tags_pinned_and_checked(module: Any) -> None:
    assert {k: v.hex() for k, v in module.DISPATCH_TAGS.items()} == EXPECTED_TAGS[module]
    ctor: list[Any] = (
        [bytes(32), _common.DUMMY_SPK, NETWORK_BYTE, 1, 1, 1, 0]
        if module is staking
        else [bytes(32), bytes(32), _common.DUMMY_SPK, NETWORK_BYTE, 1, 1]
    )
    compiled = silverscript.compile(module.SOURCE, ctor)
    assert {str(e.name): bytes(e.dispatch_tag).hex() for e in compiled.abi} == EXPECTED_TAGS[module]
    with pytest.raises(RuntimeError, match="dispatch tags differ"):
        _common.check_dispatch_tags("x", module.SOURCE, ctor, {"nope": b"\x00\x00\x00\x00"})
    with pytest.raises(TypeError):
        module.DISPATCH_TAGS["refund"] = b"\x00"  # MappingProxyType is read-only


def test_all_contracts_compile_and_are_key_bound() -> None:
    s1 = streaming.redeem_script(BUYER, SELLER, TREASURY)
    s2 = streaming.redeem_script(OTHER, SELLER, TREASURY)
    k1 = staking.redeem_script(BUYER, TREASURY)
    v1 = voucher.redeem_script(BUYER, SELLER, TREASURY)
    assert len({s1, s2, k1, v1}) == 4
    assert streaming.redeem_script(BUYER, SELLER, TREASURY) == s1  # deterministic
    assert BUYER in s1 and SELLER in s1 and treasury_spk() in s1


@pytest.mark.parametrize(
    "address",
    [
        streaming_vault_address(BUYER, SELLER, TREASURY),
        staking_vault_address(BUYER, TREASURY),
        voucher_address(BUYER, SELLER, TREASURY),
    ],
)
def test_p2sh_addresses_are_valid_kaspatest(address: str) -> None:
    assert address.startswith("kaspatest:")
    assert Address.validate(address)
    assert str(Address(address).version) == "ScriptHash"


def test_p2sh_spk_matches_address() -> None:
    spk = streaming.vault_script_public_key(BUYER, SELLER, TREASURY)
    assert spk == _common.tn10_script_public_key(streaming_vault_address(BUYER, SELLER, TREASURY))
    assert staking.vault_script_public_key(BUYER, TREASURY) == _common.tn10_script_public_key(
        staking_vault_address(BUYER, TREASURY)
    )
    assert voucher.voucher_script_public_key(BUYER, SELLER, TREASURY) == _common.tn10_script_public_key(
        voucher_address(BUYER, SELLER, TREASURY)
    )


def test_get_covenant_params_complete_and_immutable() -> None:
    params = get_covenant_params()
    assert params is get_covenant_params()
    assert params.network == "kaspa:testnet-10" and params.network_byte == 2 and params.address_prefix == "kaspatest"
    assert params.min_out_sompi == MIN_OUT == 20_000_000
    assert params.fee_per_mille == 15 and params.fee_bps == 150
    assert params.min_stake_sompi == MIN_STAKE_SOMPI == 1_000_000_000
    assert params.unbond_age_daa == UNBOND_AGE_DAA == 36_000
    for pin, module in (
        (params.streaming_vault, streaming),
        (params.node_staking_vault, staking),
        (params.compute_voucher, voucher),
    ):
        assert pin.source_sha256 == EXPECTED_SHA256[module]
        assert {e.name: e.dispatch_tag for e in pin.entrypoints} == EXPECTED_TAGS[module]
        for tag in pin.domain_tags:
            assert tag.tag_hash == hashlib.sha256(tag.tag.encode()).hexdigest()
    assert {t.tag for t in params.compute_voucher.domain_tags} == {
        "KasGate-Compute-Voucher-Transfer-v1",
        "KasGate-Compute-Voucher-v1",
    }
    assert params.streaming_vault.domain_tags[0].tag == "KasGate-Streaming-Vault-v1"
    assert params.node_staking_vault.domain_tags[0].tag == "KasGate-Node-Stake-Equivocation-v1"
    with pytest.raises(ValidationError):
        params.min_out_sompi = 1
    dumped = params.model_dump()
    assert "mainnet" not in str(dumped).lower().replace("reserved", "")


def test_sil_tag_hashes_match_python() -> None:
    assert streaming.STREAMING_TAG_HASH.hex() in streaming.SOURCE
    assert staking.EQUIVOCATION_TAG_HASH.hex() in staking.SOURCE
    assert voucher.TRANSFER_TAG_HASH.hex() in voucher.SOURCE
    assert voucher.REDEMPTION_TAG_HASH.hex() in voucher.SOURCE


# --------------------------------------------------------------------------- common invariants


@pytest.mark.parametrize("network", [2, b"\x02", "kaspa:testnet-10", "testnet-10"])
def test_require_tn10_accepts(network: object) -> None:
    assert _common.require_tn10(network) == NETWORK_BYTE


@pytest.mark.parametrize("network", [1, b"\x01", "kaspa:mainnet", "mainnet", True, None, 0, b"\x02\x00", "testnet-11"])
def test_require_tn10_fails_closed(network: object) -> None:
    with pytest.raises(CovenantError) as exc:
        _common.require_tn10(network)
    assert exc.value.code == "wrong_network"


def test_fee_math() -> None:
    assert covenant_fee(1) == MIN_OUT
    assert covenant_fee(1_333_333_333) == 20_000_000
    assert covenant_fee(1_333_333_334) == 20_000_001  # ceil
    assert covenant_fee(10_000_000_000) == 150_000_000
    with pytest.raises(CovenantError):
        covenant_fee(True)
    with pytest.raises(CovenantError):
        covenant_fee(-1)
    with pytest.raises(CovenantError):
        covenant_fee(2**63)


def test_settlement_figures_min_out_and_change() -> None:
    assert settlement_figures(40_000_000).seller_out_sompi == MIN_OUT
    with pytest.raises(CovenantError) as exc:
        settlement_figures(39_999_999)
    assert exc.value.code == "below_min_out"
    figures = settlement_figures(SETTLED, CAPACITY)
    assert figures.change_min_sompi == CAPACITY - SETTLED - MAX_MINER_FEE_SOMPI
    dust = settlement_figures(SETTLED, SETTLED + MAX_MINER_FEE_SOMPI + MIN_OUT - 1)
    assert dust.change_min_sompi is None
    with pytest.raises(CovenantError) as exc:
        settlement_figures(SETTLED, SETTLED - 1)
    assert exc.value.code == "over_capacity"
    with pytest.raises(dataclasses.FrozenInstanceError):
        figures.fee_sompi = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("value", "code"),
    [(True, "bad_type"), (1.0, "bad_type"), ("1", "bad_type"), (-1, "out_of_range"), (2**64 - 1, "out_of_range")],
)
def test_require_int_strict(value: object, code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        _common.require_int("x", value)
    assert exc.value.code == code


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (bytes(31), "bad_length"),
        (bytes(33), "bad_length"),
        ("zz" * 32, "bad_hex"),
        (123, "bad_type"),
        (NOT_ON_CURVE, "bad_pubkey"),
    ],
)
def test_require_xonly_pubkey_strict(value: object, code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        _common.require_xonly_pubkey("k", value)
    assert exc.value.code == code


def test_hex_inputs_accepted() -> None:
    assert _common.require_xonly_pubkey("k", BUYER.hex()) == BUYER


def test_constructor_validation() -> None:
    with pytest.raises(CovenantError, match="same_party"):
        streaming.redeem_script(BUYER, BUYER, TREASURY)
    with pytest.raises(CovenantError, match="same_party"):
        voucher.redeem_script(SELLER, SELLER, TREASURY)
    with pytest.raises(CovenantError, match="wrong_network"):
        streaming.redeem_script(BUYER, SELLER, TREASURY, network=1)
    with pytest.raises(CovenantError, match="wrong_network"):
        staking.redeem_script(BUYER, TREASURY, network="kaspa:mainnet")
    with pytest.raises(CovenantError, match="wrong_network"):
        voucher.redeem_script(BUYER, SELLER, TREASURY, network=b"\x01")
    with pytest.raises(CovenantError, match="bad_address"):
        streaming.redeem_script(BUYER, SELLER, "kaspa:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en")
    with pytest.raises(CovenantError, match="out_of_range"):
        streaming.redeem_script(BUYER, SELLER, TREASURY, timeout_age_daa=0)
    with pytest.raises(CovenantError, match="bad_type"):
        voucher.redeem_script(BUYER, SELLER, TREASURY, expiry_age_daa=True)
    with pytest.raises(CovenantError, match="out_of_range"):
        streaming.redeem_script(BUYER, SELLER, TREASURY, max_miner_fee=MIN_OUT + 1)
    with pytest.raises(CovenantError, match="below_min_out"):
        staking.redeem_script(BUYER, TREASURY, min_stake_sompi=MIN_OUT, max_miner_fee=1)
    p2sh = streaming_vault_address(BUYER, SELLER, TREASURY)
    assert staking.tn10_slash_script_public_key(p2sh)[2:3] == b"\xaa"  # P2SH burn / treasury SPK is allowed
    with pytest.raises(CovenantError, match="bad_pubkey"):
        streaming.redeem_script(NOT_ON_CURVE, SELLER, TREASURY)


# --------------------------------------------------------------------------- streaming vault


def batch_sig(
    seq: int = 5, calls: int = 3, settled: int = SETTLED, secret: bytes = BUYER_SECRET, cov: bytes = COV
) -> bytes:
    return sign_streaming_batch_voucher(
        secret, network=2, covenant_id=cov, sequence=seq, batch_calls=calls, settled_sompi=settled
    )


def verify_batch(**overrides: Any) -> streaming.StreamingBatchVoucher:
    kwargs: dict[str, Any] = {
        "network": "kaspa:testnet-10",
        "covenant_id": COV,
        "buyer_pubkey": BUYER,
        "sequence": 5,
        "batch_calls": 3,
        "settled_sompi": SETTLED,
        "signature": batch_sig(),
        "capacity_sompi": CAPACITY,
    }
    kwargs.update(overrides)
    return verify_streaming_batch_voucher(**kwargs)


def test_streaming_digest_preimage() -> None:
    th = hashlib.sha256(b"KasGate-Streaming-Vault-v1").digest()
    pre = (
        th + th + b"\x02" + COV + (5).to_bytes(8, "little") + (3).to_bytes(8, "little") + SETTLED.to_bytes(8, "little")
    )
    assert batch_voucher_digest(2, COV, 5, 3, SETTLED) == hashlib.sha256(pre).digest()


def test_streaming_valid_voucher() -> None:
    result = verify_batch()
    assert result.sequence == 5 and result.batch_calls == 3
    assert result.figures.fee_sompi == MIN_OUT and result.figures.seller_out_sompi == SETTLED - MIN_OUT
    assert verify_batch(previous_sequence=4, previous_settled_sompi=SETTLED).settled_sompi == SETTLED


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"signature": batch_sig(secret=OTHER_SECRET)}, "bad_signature"),
        ({"signature": batch_sig(cov=COV2)}, "bad_signature"),
        ({"signature": batch_sig(seq=6)}, "bad_signature"),
        ({"signature": batch_sig(calls=4)}, "bad_signature"),
        ({"signature": batch_sig(settled=SETTLED + 1)}, "bad_signature"),
        ({"buyer_pubkey": OTHER}, "bad_signature"),
        ({"network": 1}, "wrong_network"),
        ({"network": "kaspa:mainnet"}, "wrong_network"),
        ({"sequence": 0}, "out_of_range"),
        ({"batch_calls": 0}, "out_of_range"),
        ({"sequence": True}, "bad_type"),
        ({"settled_sompi": 39_999_999}, "below_min_out"),
        ({"settled_sompi": 2**64 - 1}, "out_of_range"),
        ({"capacity_sompi": SETTLED - 1}, "over_capacity"),
        ({"previous_sequence": 5}, "stale_sequence"),
        ({"previous_settled_sompi": SETTLED + 1}, "settled_decreased"),
        ({"signature": bytes(63)}, "bad_length"),
        ({"covenant_id": bytes(31)}, "bad_length"),
        ({"buyer_pubkey": bytes(33)}, "bad_length"),
    ],
)
def test_streaming_rejections(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        verify_batch(**overrides)
    assert exc.value.code == code


def test_streaming_coop_close_and_refund_figures() -> None:
    figures = coop_close_figures(settled_sompi=1_333_333_334, capacity_sompi=CAPACITY)
    assert figures.fee_sompi == 20_000_001 and figures.seller_out_sompi == 1_313_333_333
    with pytest.raises(CovenantError, match="below_min_out"):
        coop_close_figures(settled_sompi=MIN_OUT, capacity_sompi=CAPACITY)
    assert refund_min_output(capacity_sompi=CAPACITY) == CAPACITY - MAX_MINER_FEE_SOMPI
    with pytest.raises(CovenantError, match="below_min_out"):
        refund_min_output(capacity_sompi=MIN_OUT)


def streaming_ctor() -> list[Any]:
    return [BUYER, SELLER, treasury_spk(), NETWORK_BYTE, streaming.TIMEOUT_AGE_DAA, MAX_MINER_FEE_SOMPI]


def streaming_close(
    entry: str = "batch_close",
    *,
    seq: int = 5,
    calls: int = 3,
    settled: int = SETTLED,
    sig: bytes | None = None,
    outputs: list[dict[str, Any]] | None = None,
    capacity: int = CAPACITY,
) -> str | None:
    scenario = {
        "inputs": [{"utxo_value": capacity, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": outputs if outputs is not None else close_outputs(settled, SELLER, BUYER, capacity),
    }
    if entry == "coop_close":
        args: list[Any] = [DUMMY_TX_SIG, DUMMY_TX_SIG, settled]
    else:
        args = [DUMMY_TX_SIG, sig if sig is not None else batch_sig(seq, calls, settled), seq, calls, settled]
    return run(streaming, entry, args, streaming_ctor(), scenario)


def test_streaming_onchain_parity_happy_paths() -> None:
    assert streaming_close() is None
    assert streaming_close(settled=1_333_333_334) is None
    assert streaming_close("coop_close") is None
    cap = SETTLED + MAX_MINER_FEE_SOMPI + MIN_OUT - 1  # change would be dust -> exactly 2 outputs
    assert streaming_close(capacity=cap) is None
    assert streaming_close("coop_close", capacity=cap) is None


def test_streaming_onchain_parity_rejections() -> None:
    csfs = "require(checkMsgSig(voucher_sig, sha256(msg), buyer));"
    assert streaming_close(sig=batch_sig(secret=OTHER_SECRET)) == csfs
    assert streaming_close(sig=batch_sig(calls=4)) == csfs
    assert streaming_close(sig=batch_sig(cov=COV2)) == csfs
    assert streaming_close(seq=0, sig=batch_sig(seq=1)) == "require(sequence >= 1);"
    assert streaming_close(calls=0, sig=batch_sig(calls=1)) == "require(batch_calls >= 1);"
    dust = [
        {"value": 19_999_999, "script": out_script(p2pk(SELLER))},
        {"value": MIN_OUT, "script": out_script(treasury_spk())},
    ]
    assert streaming_close(settled=39_999_999, outputs=dust) == "require(settled - fee >= MIN_OUT);"
    outputs = close_outputs(SETTLED, SELLER, BUYER)
    outputs[1]["value"] -= 1
    assert streaming_close(outputs=outputs) == "require(tx.outputs[1].value == fee);"
    outputs = close_outputs(SETTLED, OTHER, BUYER)
    assert streaming_close(outputs=outputs) == "require(tx.outputs[0].scriptPubKey == byte[](seller_spk));"
    outputs = close_outputs(SETTLED, SELLER, BUYER)
    outputs[2]["value"] -= 1
    assert (
        streaming_close("coop_close", outputs=outputs) == "require(tx.outputs[2].value >= remainder - max_miner_fee);"
    )


def test_streaming_refund_age() -> None:
    def refund(age: int) -> str | None:
        scenario = {
            "inputs": [{"utxo_value": CAPACITY, "covenant_id": COV.hex(), "sequence": age}],
            "outputs": [{"value": CAPACITY - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(BUYER))}],
        }
        return run(streaming, "refund", [DUMMY_TX_SIG], streaming_ctor(), scenario)

    assert refund(streaming.TIMEOUT_AGE_DAA - 1) == "require(this.ageDaa >= timeout_age_daa);"
    assert refund(streaming.TIMEOUT_AGE_DAA) is None


# --------------------------------------------------------------------------- node staking vault


def epoch_sig(payload: bytes, secret: bytes = BUYER_SECRET, cov: bytes = COV, epoch: bytes = EPOCH) -> bytes:
    return sign_epoch_payload(secret, network=2, covenant_id=cov, epoch_hash=epoch, payload=payload)


def verify_proof(**overrides: Any) -> staking.EquivocationProof:
    kwargs: dict[str, Any] = {
        "network": 2,
        "covenant_id": COV,
        "node_pubkey": BUYER,
        "epoch_hash": EPOCH,
        "payload_a": PAYLOAD_A,
        "sig_a": epoch_sig(PAYLOAD_A),
        "payload_b": PAYLOAD_B,
        "sig_b": epoch_sig(PAYLOAD_B),
        "stake_sompi": MIN_STAKE_SOMPI,
    }
    kwargs.update(overrides)
    return verify_equivocation_proof(**kwargs)


def test_staking_tn10_defaults() -> None:
    assert staking.MIN_STAKE_SOMPI == 1_000_000_000
    assert staking.UNBOND_AGE_DAA == 36_000
    assert staking.STATE_ACTIVE == 0 and staking.STATE_UNBONDING == 1
    assert MIN_STAKE_FUNDING_SOMPI == MIN_STAKE_SOMPI + MAX_MINER_FEE_SOMPI
    assert staking.tn10_slash_script_public_key(TREASURY) == treasury_spk()


def test_staking_digest_preimage() -> None:
    th = hashlib.sha256(b"KasGate-Node-Stake-Equivocation-v1").digest()
    pre = th + th + b"\x02" + COV + EPOCH + PAYLOAD_A
    assert equivocation_digest("testnet-10", COV, EPOCH, PAYLOAD_A) == hashlib.sha256(pre).digest()


def test_staking_valid_proof() -> None:
    proof = verify_proof()
    assert proof.min_slash_output_sompi == MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI
    assert verify_proof(stake_sompi=None).min_slash_output_sompi is None


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"payload_b": PAYLOAD_A, "sig_b": epoch_sig(PAYLOAD_A)}, "same_payload"),
        ({"sig_a": epoch_sig(PAYLOAD_A, secret=OTHER_SECRET)}, "bad_signature"),
        ({"sig_b": epoch_sig(PAYLOAD_B, secret=OTHER_SECRET)}, "bad_signature"),
        ({"sig_a": epoch_sig(PAYLOAD_B)}, "bad_signature"),
        ({"epoch_hash": hashlib.sha256(b"epoch-43").digest()}, "bad_signature"),
        ({"covenant_id": COV2}, "bad_signature"),
        ({"network": 1}, "wrong_network"),
        ({"network": "kaspa:mainnet"}, "wrong_network"),
        ({"stake_sompi": MIN_STAKE_SOMPI - 1}, "under_staked"),
        ({"payload_a": bytes(31)}, "bad_length"),
        ({"epoch_hash": bytes(33)}, "bad_length"),
        ({"sig_b": bytes(65)}, "bad_length"),
        ({"node_pubkey": NOT_ON_CURVE}, "bad_pubkey"),
        ({"stake_sompi": True}, "bad_type"),
    ],
)
def test_staking_rejections(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        verify_proof(**overrides)
    assert exc.value.code == code


def staking_ctor(state: int = STATE_ACTIVE, network: bytes = NETWORK_BYTE, slash_spk: bytes | None = None) -> list[Any]:
    spk = slash_spk if slash_spk is not None else treasury_spk()
    return [BUYER, spk, network, MIN_STAKE_SOMPI, UNBOND_AGE_DAA, MAX_MINER_FEE_SOMPI, state]


def stake_input(
    value: int = MIN_STAKE_SOMPI, *, state: int = STATE_ACTIVE, age: int = 0, cov: bytes | None = COV
) -> dict[str, Any]:
    inp: dict[str, Any] = {"utxo_value": value, "sequence": age, "state": {"state": state}}
    if cov is not None:
        inp["covenant_id"] = cov.hex()
    return inp


def slash(
    *,
    sig_a: bytes | None = None,
    sig_b: bytes | None = None,
    pb: bytes = PAYLOAD_B,
    stake: int = MIN_STAKE_SOMPI,
    outputs: list[dict[str, Any]] | None = None,
    state: int = STATE_ACTIVE,
    age: int = 0,
    ctor: list[Any] | None = None,
    inputs: list[dict[str, Any]] | None = None,
) -> str | None:
    scenario = {
        "inputs": inputs if inputs is not None else [stake_input(stake, state=state, age=age)],
        "outputs": outputs
        if outputs is not None
        else [{"value": stake - MAX_MINER_FEE_SOMPI, "script": out_script(treasury_spk())}],
    }
    args = [sig_a or epoch_sig(PAYLOAD_A), sig_b or epoch_sig(pb), EPOCH, PAYLOAD_A, pb]
    return run(staking, "slash", args, ctor if ctor is not None else staking_ctor(state), scenario)


def unbonding_output(value: int, *, state: int = STATE_UNBONDING, cov: bytes | None = COV) -> dict[str, Any]:
    out: dict[str, Any] = {"value": value, "state": {"state": state}}
    if cov is not None:
        out["covenant_id"] = cov.hex()
        out["authorizing_input"] = 0
    return out


STAKE = MIN_STAKE_FUNDING_SOMPI


def initiate(
    *,
    state: int = STATE_ACTIVE,
    stake: int = STAKE,
    outputs: list[dict[str, Any]] | None = None,
    ctor: list[Any] | None = None,
    inputs: list[dict[str, Any]] | None = None,
) -> str | None:
    scenario = {
        "inputs": inputs if inputs is not None else [stake_input(stake, state=state)],
        "outputs": outputs if outputs is not None else [unbonding_output(stake - MAX_MINER_FEE_SOMPI)],
    }
    return run(staking, "initiate_unbond", [DUMMY_TX_SIG], ctor if ctor is not None else staking_ctor(state), scenario)


def complete(*, state: int, age: int, inputs: list[dict[str, Any]] | None = None) -> str | None:
    scenario = {
        "inputs": inputs if inputs is not None else [stake_input(STAKE, state=state, age=age)],
        "outputs": [{"value": STAKE - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(BUYER))}],
    }
    return run(staking, "complete_unbond", [DUMMY_TX_SIG], staking_ctor(state), scenario)


def test_staking_onchain_parity() -> None:
    assert slash() is None
    assert slash(pb=PAYLOAD_A) == "require(payload_a != payload_b);"
    assert slash(sig_a=epoch_sig(PAYLOAD_A, secret=OTHER_SECRET)) == (
        "require(checkMsgSig(sig_a, sha256(prefix + byte[](payload_a)), node_pubkey));"
    )
    assert slash(sig_b=epoch_sig(PAYLOAD_B, cov=COV2)) == (
        "require(checkMsgSig(sig_b, sha256(prefix + byte[](payload_b)), node_pubkey));"
    )
    stolen = [{"value": MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(OTHER))}]
    assert slash(outputs=stolen) == "require(tx.outputs[0].scriptPubKey == slash_spk);"
    short = [{"value": MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI - 1, "script": out_script(treasury_spk())}]
    assert slash(outputs=short) == "require(tx.outputs[0].value >= min_stake_sompi - max_miner_fee);"
    big = 5 * MIN_STAKE_SOMPI
    skim = [{"value": big - MAX_MINER_FEE_SOMPI - 1, "script": out_script(treasury_spk())}]
    assert slash(stake=big, outputs=skim) == "require(tx.outputs[0].value >= stake - max_miner_fee);"
    split = [
        {"value": MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI, "script": out_script(treasury_spk())},
        {"value": MIN_OUT, "script": out_script(p2pk(OTHER))},
    ]
    assert slash(stake=MIN_STAKE_SOMPI + MIN_OUT, outputs=split) == "require(tx.outputs.length == 1);"


def test_staking_two_phase_active_state() -> None:
    # ACTIVE, even far past unbond_age_daa: no direct exit, but slashable.
    assert complete(state=STATE_ACTIVE, age=UNBOND_AGE_DAA * 10) == "require(state == 1);"
    assert slash(state=STATE_ACTIVE, age=UNBOND_AGE_DAA * 10) is None


def test_staking_initiate_unbond_transition() -> None:
    assert initiate() is None
    assert initiate(state=STATE_UNBONDING) == "require(state == 0);"
    # the successor must carry state 1 (not 0) in the same template ...
    assert initiate(outputs=[unbonding_output(STAKE - MAX_MINER_FEE_SOMPI, state=STATE_ACTIVE)]) is not None
    # ... and keep the covenant id (otherwise slash would lose its cov_id binding)
    assert initiate(outputs=[unbonding_output(STAKE - MAX_MINER_FEE_SOMPI, cov=None)]) == (
        "require(OpCovOutputCount(cov_id) == 1);"
    )
    assert initiate(outputs=[unbonding_output(STAKE - MAX_MINER_FEE_SOMPI - 1)]) == (
        "require(tx.outputs[0].value >= stake - max_miner_fee);"
    )
    # never below min_stake_sompi, so the UNBONDING UTXO stays slashable
    assert initiate(stake=MIN_STAKE_SOMPI, outputs=[unbonding_output(MIN_STAKE_SOMPI - 1)]) == (
        "require(tx.outputs[0].value >= min_stake_sompi);"
    )
    two = [unbonding_output(STAKE - 2 * MIN_OUT), {"value": MIN_OUT, "script": out_script(p2pk(BUYER))}]
    assert initiate(outputs=two) == "require(tx.outputs.length == 1);"
    # the compiled init_state=1 script is exactly the validated successor (what staking.py derives with state=1)
    successor = silverscript.compile(logic_source(staking), staking_ctor(STATE_UNBONDING)).bytecode
    script = _common.p2sh_script_public_key(bytes(successor))
    out = {"value": STAKE - MAX_MINER_FEE_SOMPI, "covenant_id": COV.hex(), "authorizing_input": 0}
    assert initiate(outputs=[{**out, "script": out_script(script)}]) is None
    stale = silverscript.compile(logic_source(staking), staking_ctor(STATE_ACTIVE)).bytecode
    assert initiate(outputs=[{**out, "script": out_script(_common.p2sh_script_public_key(bytes(stale)))}]) is not None


def test_staking_two_phase_unbonding_state() -> None:
    assert complete(state=STATE_UNBONDING, age=UNBOND_AGE_DAA - 1) == "require(this.ageDaa >= unbond_age_daa);"
    assert slash(state=STATE_UNBONDING, age=UNBOND_AGE_DAA - 1) is None
    assert complete(state=STATE_UNBONDING, age=UNBOND_AGE_DAA) is None
    assert slash(state=STATE_UNBONDING, age=UNBOND_AGE_DAA) is None


def test_staking_self_slash_spk_rejected_onchain() -> None:
    ctor = staking_ctor(slash_spk=p2pk(BUYER))
    own = [{"value": MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(BUYER))}]
    assert slash(ctor=ctor, outputs=own) == "require(slash_spk != byte[](node_spk));"
    assert initiate(ctor=ctor) == "require(slash_spk != byte[](node_spk));"


def test_staking_python_helpers() -> None:
    assert staking.vault_address(BUYER, TREASURY) != staking.vault_address(BUYER, TREASURY, state=STATE_UNBONDING)
    with pytest.raises(CovenantError, match="out_of_range"):
        staking.redeem_script(BUYER, TREASURY, state=2)
    assert complete_unbond_allowed(state=STATE_UNBONDING, utxo_age_daa=UNBOND_AGE_DAA)
    assert not complete_unbond_allowed(state=STATE_UNBONDING, utxo_age_daa=UNBOND_AGE_DAA - 1)
    assert not complete_unbond_allowed(state=STATE_ACTIVE, utxo_age_daa=10 * UNBOND_AGE_DAA)
    assert initiate_unbond_min_output(stake_sompi=STAKE) == MIN_STAKE_SOMPI
    assert initiate_unbond_min_output(stake_sompi=5 * MIN_STAKE_SOMPI) == 5 * MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI
    with pytest.raises(CovenantError, match="under_staked"):
        initiate_unbond_min_output(stake_sompi=MIN_STAKE_SOMPI)
    assert slash_min_output(stake_sompi=STAKE) == MIN_STAKE_SOMPI
    with pytest.raises(CovenantError, match="under_staked"):
        slash_min_output(stake_sompi=MIN_STAKE_SOMPI - 1)


def test_validate_slash_spk() -> None:
    assert validate_slash_spk(treasury_spk(), node_pubkey=BUYER) == treasury_spk()
    assert validate_slash_spk(treasury_spk(), node_pubkey=BUYER, canonical_treasury_spk=treasury_spk())
    for spk, kwargs, code in [
        (p2pk(BUYER), {}, "self_slash_spk"),
        (p2pk(OTHER), {"canonical_treasury_spk": treasury_spk()}, "invalid_slash_spk"),
        (b"\x00\x01" + p2pk(OTHER)[2:], {}, "invalid_slash_spk"),
        (b"\x00", {}, "invalid_slash_spk"),
    ]:
        with pytest.raises(CovenantError) as exc:
            validate_slash_spk(spk, node_pubkey=BUYER, **kwargs)
        assert exc.value.code == code
    own_address = PrivateKey(BUYER_SECRET.hex()).to_address("testnet").to_string()
    assert _common.tn10_script_public_key(own_address) == p2pk(BUYER)
    with pytest.raises(CovenantError) as exc:
        staking.redeem_script(BUYER, own_address)
    assert exc.value.code == "self_slash_spk"
    with pytest.raises(CovenantError) as exc:
        staking.redeem_script(BUYER, TREASURY, canonical_treasury_spk=p2pk(OTHER))
    assert exc.value.code == "invalid_slash_spk"


def test_equivocation_proof_slash_spk_checks() -> None:
    assert verify_proof(slash_spk=treasury_spk(), expected_slash_spk=treasury_spk()).node_pubkey == BUYER
    for overrides, code in [
        ({"slash_spk": p2pk(BUYER)}, "self_slash_spk"),
        ({"slash_spk": p2pk(OTHER), "expected_slash_spk": treasury_spk()}, "invalid_slash_spk"),
        ({"expected_slash_spk": treasury_spk()}, "invalid_slash_spk"),
        ({"covenant_id": bytes(32)}, "zero_covenant_id"),
    ]:
        with pytest.raises(CovenantError) as exc:
            verify_proof(**overrides)
        assert exc.value.code == code


# --------------------------------------------------------------------------- compute voucher

HOLDER, HOLDER_SECRET = BUYER, BUYER_SECRET
CAP = 1_000_000_000


def t_sig(sub: bytes = SUB, cap: int = CAP, secret: bytes = HOLDER_SECRET, cov: bytes = COV, network: int = 2) -> bytes:
    return sign_voucher_transfer(
        secret, network=network, covenant_id=cov, holder_pubkey=HOLDER, sub_agent_pubkey=sub, cap_sompi=cap
    )


def r_sig(
    redeemer: bytes = SUB, secret: bytes = SUB_SECRET, seq: int = 1, amount: int = SETTLED, cov: bytes = COV
) -> bytes:
    return sign_voucher_redemption(
        secret, network=2, covenant_id=cov, redeemer_pubkey=redeemer, sequence=seq, amount_sompi=amount
    )


def transfer(**overrides: Any) -> voucher.VoucherTransfer:
    kwargs: dict[str, Any] = {
        "network": 2,
        "covenant_id": COV,
        "holder_pubkey": HOLDER,
        "sub_agent_pubkey": SUB,
        "cap_sompi": CAP,
        "signature": t_sig(),
        "voucher_value_sompi": CAPACITY,
    }
    kwargs.update(overrides)
    return verify_voucher_transfer(**kwargs)


def redeem(**overrides: Any) -> voucher.VoucherRedemption:
    kwargs: dict[str, Any] = {
        "network": 2,
        "covenant_id": COV,
        "holder_pubkey": HOLDER,
        "redeemer_pubkey": SUB,
        "sequence": 1,
        "amount_sompi": SETTLED,
        "signature": r_sig(),
        "transfer": transfer(),
        "voucher_value_sompi": CAPACITY,
    }
    kwargs.update(overrides)
    return verify_voucher_redemption(**kwargs)


def test_voucher_digest_preimages() -> None:
    tt = hashlib.sha256(b"KasGate-Compute-Voucher-Transfer-v1").digest()
    tr = hashlib.sha256(b"KasGate-Compute-Voucher-v1").digest()
    assert (
        transfer_digest(2, COV, HOLDER, SUB, CAP)
        == hashlib.sha256(tt + tt + b"\x02" + COV + HOLDER + SUB + CAP.to_bytes(8, "little")).digest()
    )
    assert (
        redemption_digest(2, COV, SUB, 7, SETTLED)
        == hashlib.sha256(
            tr + tr + b"\x02" + COV + SUB + (7).to_bytes(8, "little") + SETTLED.to_bytes(8, "little")
        ).digest()
    )


def test_voucher_transfer_valid() -> None:
    result = transfer()
    assert result.sub_agent_pubkey == SUB and result.cap_sompi == CAP


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"signature": t_sig(secret=OTHER_SECRET)}, "bad_signature"),
        ({"signature": t_sig(cap=CAP + 1)}, "bad_signature"),
        ({"signature": t_sig(cov=COV2)}, "bad_signature"),
        ({"sub_agent_pubkey": OTHER}, "bad_signature"),
        ({"sub_agent_pubkey": HOLDER, "signature": t_sig(sub=HOLDER)}, "self_transfer"),
        ({"sub_agent_pubkey": NOT_ON_CURVE}, "bad_pubkey"),
        ({"sub_agent_pubkey": bytes(31)}, "bad_length"),
        ({"network": 1}, "wrong_network"),
        ({"network": "kaspa:mainnet"}, "wrong_network"),
        ({"cap_sompi": 0}, "out_of_range"),
        ({"cap_sompi": 39_999_999}, "below_min_out"),
        ({"cap_sompi": True}, "bad_type"),
        ({"voucher_value_sompi": CAP - 1}, "over_capacity"),
    ],
)
def test_voucher_transfer_rejections(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        transfer(**overrides)
    assert exc.value.code == code


def test_voucher_redemption_valid_delegated_and_holder() -> None:
    delegated = redeem()
    assert delegated.delegated and delegated.figures.fee_sompi == MIN_OUT
    direct = redeem(redeemer_pubkey=HOLDER, signature=r_sig(HOLDER, HOLDER_SECRET), transfer=None)
    assert not direct.delegated
    big = redeem(amount_sompi=CAP, signature=r_sig(amount=CAP))
    assert big.figures.fee_sompi == 20_000_000 and big.figures.seller_out_sompi == CAP - 20_000_000
    assert redeem(sequence=2, signature=r_sig(seq=2), previous_sequence=1, previous_amount_sompi=SETTLED).sequence == 2


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"signature": r_sig(secret=OTHER_SECRET)}, "bad_signature"),
        ({"signature": r_sig(amount=SETTLED + 1)}, "bad_signature"),
        ({"signature": r_sig(cov=COV2)}, "bad_signature"),
        ({"signature": r_sig(redeemer=HOLDER, secret=SUB_SECRET)}, "bad_signature"),
        ({"transfer": None}, "missing_transfer"),
        ({"redeemer_pubkey": OTHER, "signature": r_sig(OTHER, OTHER_SECRET)}, "transfer_mismatch"),
        ({"amount_sompi": CAP + 1, "signature": r_sig(amount=CAP + 1)}, "over_cap"),
        ({"amount_sompi": 39_999_999, "signature": r_sig(amount=39_999_999)}, "below_min_out"),
        ({"voucher_value_sompi": SETTLED - 1}, "over_capacity"),
        ({"network": 1}, "wrong_network"),
        ({"sequence": 0}, "out_of_range"),
        ({"previous_sequence": 1}, "stale_sequence"),
        ({"previous_amount_sompi": SETTLED + 1}, "amount_decreased"),
        ({"amount_sompi": 2**64 - 1}, "out_of_range"),
    ],
)
def test_voucher_redemption_rejections(overrides: dict[str, Any], code: str) -> None:
    with pytest.raises(CovenantError) as exc:
        redeem(**overrides)
    assert exc.value.code == code


def test_voucher_forged_transfer_object_is_reverified() -> None:
    forged = dataclasses.replace(transfer(), cap_sompi=CAPACITY)
    with pytest.raises(CovenantError) as exc:
        redeem(transfer=forged)
    assert exc.value.code == "bad_signature"
    with pytest.raises(CovenantError) as exc:
        redeem(redeemer_pubkey=HOLDER, signature=r_sig(HOLDER, HOLDER_SECRET))
    assert exc.value.code == "transfer_mismatch"


def test_voucher_expiry_refund_params() -> None:
    assert voucher.EXPIRY_AGE_DAA == 864_000
    assert refund_allowed(utxo_age_daa=864_000) and not refund_allowed(utxo_age_daa=863_999)
    with pytest.raises(CovenantError):
        refund_allowed(utxo_age_daa=-1)


def voucher_ctor() -> list[Any]:
    return [HOLDER, SELLER, treasury_spk(), NETWORK_BYTE, voucher.EXPIRY_AGE_DAA, MAX_MINER_FEE_SOMPI]


def voucher_spend(
    entry: str, args: list[Any], amount: int = SETTLED, outputs: list[dict[str, Any]] | None = None
) -> str | None:
    scenario = {
        "inputs": [{"utxo_value": CAPACITY, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": outputs if outputs is not None else close_outputs(amount, SELLER, HOLDER),
    }
    return run(voucher, entry, args, voucher_ctor(), scenario)


def test_voucher_onchain_parity() -> None:
    assert voucher_spend("redeem", [DUMMY_TX_SIG, r_sig(HOLDER, HOLDER_SECRET), 1, SETTLED]) is None
    delegated = [DUMMY_TX_SIG, t_sig(), r_sig(), SUB, CAP, 1, SETTLED]
    assert voucher_spend("redeem_delegated", delegated) is None
    bad_t = [DUMMY_TX_SIG, t_sig(secret=OTHER_SECRET), r_sig(), SUB, CAP, 1, SETTLED]
    assert voucher_spend("redeem_delegated", bad_t) == "require(checkMsgSig(transfer_sig, sha256(tmsg), holder));"
    bad_r = [DUMMY_TX_SIG, t_sig(), r_sig(secret=OTHER_SECRET), SUB, CAP, 1, SETTLED]
    assert voucher_spend("redeem_delegated", bad_r) == "require(checkMsgSig(redeem_sig, sha256(rmsg), sub_agent));"
    over = [DUMMY_TX_SIG, t_sig(), r_sig(amount=CAP + 1), SUB, CAP, 1, CAP + 1]
    assert voucher_spend("redeem_delegated", over, amount=CAP + 1) == "require(amount <= cap);"
    selfie = [DUMMY_TX_SIG, t_sig(sub=HOLDER), r_sig(HOLDER, HOLDER_SECRET), HOLDER, CAP, 1, SETTLED]
    assert voucher_spend("redeem_delegated", selfie) == "require(byte[](sub_agent) != byte[](holder));"
    bad_h = [DUMMY_TX_SIG, r_sig(), 1, SETTLED]  # sub-agent sig on the holder-only path
    assert voucher_spend("redeem", bad_h) == "require(checkMsgSig(redeem_sig, sha256(msg), holder));"
    dust = [DUMMY_TX_SIG, r_sig(HOLDER, HOLDER_SECRET, amount=39_999_999), 1, 39_999_999]
    outputs = [
        {"value": 19_999_999, "script": out_script(p2pk(SELLER))},
        {"value": MIN_OUT, "script": out_script(treasury_spk())},
    ]
    assert voucher_spend("redeem", dust, outputs=outputs) == "require(amount - fee >= MIN_OUT);"


def test_voucher_refund_age() -> None:
    def refund(age: int) -> str | None:
        scenario = {
            "inputs": [{"utxo_value": CAPACITY, "covenant_id": COV.hex(), "sequence": age}],
            "outputs": [{"value": CAPACITY - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(HOLDER))}],
        }
        return run(voucher, "refund", [DUMMY_TX_SIG], voucher_ctor(), scenario)

    assert refund(voucher.EXPIRY_AGE_DAA - 1) == "require(this.ageDaa >= expiry_age_daa);"
    assert refund(voucher.EXPIRY_AGE_DAA) is None


def test_sign_helpers_reject_bad_secret() -> None:
    with pytest.raises(ValueError):
        sign_schnorr(bytes(32), bytes(32), bytes(32))


# --------------------------------------------------------------------------- QA round 1 regressions

EXTRA_INPUT: dict[str, Any] = {"utxo_value": MIN_STAKE_SOMPI, "sequence": 0}


MULTI_INPUT_CASES: list[tuple[str, Any, str]] = [
    ("streaming", streaming, "coop_close"),
    ("streaming", streaming, "batch_close"),
    ("streaming", streaming, "refund"),
    ("voucher", voucher, "redeem"),
    ("voucher", voucher, "redeem_delegated"),
    ("voucher", voucher, "refund"),
    ("staking", staking, "slash"),
    ("staking", staking, "initiate_unbond"),
    ("staking", staking, "complete_unbond"),
]


def _single_input_call(name: str, entry: str) -> tuple[Any, list[Any], list[Any], dict[str, Any]]:
    """(module, args, ctor, scenario) of a VALID single-input spend of `entry`."""
    if name == "streaming":
        inp = {"utxo_value": CAPACITY, "covenant_id": COV.hex(), "sequence": streaming.TIMEOUT_AGE_DAA}
        args: dict[str, list[Any]] = {
            "coop_close": [DUMMY_TX_SIG, DUMMY_TX_SIG, SETTLED],
            "batch_close": [DUMMY_TX_SIG, batch_sig(), 5, 3, SETTLED],
            "refund": [DUMMY_TX_SIG],
        }
        return (
            streaming,
            args[entry],
            streaming_ctor(),
            {"inputs": [inp], "outputs": close_outputs(SETTLED, SELLER, BUYER)},
        )
    if name == "voucher":
        inp = {"utxo_value": CAPACITY, "covenant_id": COV.hex(), "sequence": voucher.EXPIRY_AGE_DAA}
        args = {
            "redeem": [DUMMY_TX_SIG, r_sig(HOLDER, HOLDER_SECRET), 1, SETTLED],
            "redeem_delegated": [DUMMY_TX_SIG, t_sig(), r_sig(), SUB, CAP, 1, SETTLED],
            "refund": [DUMMY_TX_SIG],
        }
        return (
            voucher,
            args[entry],
            voucher_ctor(),
            {"inputs": [inp], "outputs": close_outputs(SETTLED, SELLER, HOLDER)},
        )
    if entry == "slash":
        scenario = {
            "inputs": [stake_input(STAKE)],
            "outputs": [{"value": STAKE - MAX_MINER_FEE_SOMPI, "script": out_script(treasury_spk())}],
        }
        args_s: list[Any] = [epoch_sig(PAYLOAD_A), epoch_sig(PAYLOAD_B), EPOCH, PAYLOAD_A, PAYLOAD_B]
        return staking, args_s, staking_ctor(), scenario
    if entry == "initiate_unbond":
        scenario = {"inputs": [stake_input(STAKE)], "outputs": [unbonding_output(STAKE - MAX_MINER_FEE_SOMPI)]}
        return staking, [DUMMY_TX_SIG], staking_ctor(), scenario
    scenario = {
        "inputs": [stake_input(STAKE, state=STATE_UNBONDING, age=UNBOND_AGE_DAA)],
        "outputs": [{"value": STAKE - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(BUYER))}],
    }
    return staking, [DUMMY_TX_SIG], staking_ctor(STATE_UNBONDING), scenario


@pytest.mark.parametrize(("name", "module", "entry"), MULTI_INPUT_CASES)
def test_every_entrypoint_rejects_multi_input_spends(name: str, module: Any, entry: str) -> None:
    mod, args, ctor, scenario = _single_input_call(name, entry)
    assert mod is module
    assert run(mod, entry, args, ctor, scenario) is None  # the single-input spend is valid ...
    aliased = {**scenario, "inputs": [*scenario["inputs"], dict(EXTRA_INPUT)]}
    assert run(mod, entry, args, ctor, aliased) == "require(tx.inputs.length == 1);"  # ... a 2-input one is not
    outputs = [{**o, "authorizing_input": 1} if "authorizing_input" in o else o for o in scenario["outputs"]]
    swapped = {"inputs": [dict(EXTRA_INPUT), *scenario["inputs"]], "outputs": outputs, "active_input_index": 1}
    assert run(mod, entry, args, ctor, swapped) == "require(tx.inputs.length == 1);"


COV_ENTRIES = [
    ("streaming", "batch_close"),
    ("voucher", "redeem"),
    ("voucher", "redeem_delegated"),
    ("staking", "slash"),
    ("staking", "initiate_unbond"),
]


@pytest.mark.parametrize(("name", "entry"), COV_ENTRIES)
def test_zero_or_missing_covenant_id_rejected_onchain(name: str, entry: str) -> None:
    mod, args, ctor, scenario = _single_input_call(name, entry)
    zero = [{**scenario["inputs"][0], "covenant_id": bytes(32).hex()}]
    zero_out = [{**o, "covenant_id": bytes(32).hex()} if "covenant_id" in o else o for o in scenario["outputs"]]
    missing = [{k: v for k, v in scenario["inputs"][0].items() if k != "covenant_id"}]
    drop = ("covenant_id", "authorizing_input")
    missing_out = [{k: v for k, v in o.items() if k not in drop} for o in scenario["outputs"]]
    expected = "require(cov_id != byte[32](0x" + "00" * 32 + "));"
    assert run(mod, entry, args, ctor, {"inputs": zero, "outputs": zero_out}) == expected
    assert run(mod, entry, args, ctor, {"inputs": missing, "outputs": missing_out}) == expected


NETWORK_ENTRIES = [
    ("streaming", "coop_close"),
    ("streaming", "batch_close"),
    ("voucher", "redeem"),
    ("voucher", "redeem_delegated"),
    ("staking", "slash"),
    ("staking", "initiate_unbond"),
]


@pytest.mark.parametrize(("name", "entry"), NETWORK_ENTRIES)
@pytest.mark.parametrize("network", [b"\x00", b"\x01"])
def test_non_tn10_network_byte_rejected_onchain(name: str, entry: str, network: bytes) -> None:
    mod, args, ctor, scenario = _single_input_call(name, entry)
    bad = list(ctor)
    bad[2 if mod is staking else 3] = network
    assert run(mod, entry, args, bad, scenario) == "require(network == byte[1](0x02));"


def test_zero_covenant_id_rejected_in_python() -> None:
    zero = bytes(32)
    calls: list[Callable[[], object]] = [
        lambda: batch_voucher_digest(2, zero, 1, 1, SETTLED),
        lambda: equivocation_digest(2, zero, EPOCH, PAYLOAD_A),
        lambda: transfer_digest(2, zero, HOLDER, SUB, CAP),
        lambda: redemption_digest(2, zero, SUB, 1, SETTLED),
        lambda: verify_batch(covenant_id=zero),
        lambda: transfer(covenant_id=zero),
        lambda: redeem(covenant_id=zero),
        lambda: _common.require_covenant_id("00" * 32),
    ]
    for call in calls:
        with pytest.raises(CovenantError) as exc:
            call()
        assert exc.value.code == "zero_covenant_id"


def test_fee_base_overflow_guard_python() -> None:
    assert MAX_FEE_BASE_SOMPI == 614_891_469_123_651_653 == (2**63 - 1 - 999) // 15
    assert MAX_FEE_BASE_SOMPI * 15 + 999 <= 2**63 - 1 < (MAX_FEE_BASE_SOMPI + 1) * 15 + 999
    assert covenant_fee(MAX_FEE_BASE_SOMPI) == (MAX_FEE_BASE_SOMPI * 15 + 999) // 1000
    assert (
        verify_batch(
            settled_sompi=MAX_FEE_BASE_SOMPI,
            signature=batch_sig(settled=MAX_FEE_BASE_SOMPI),
            capacity_sompi=None,
        ).settled_sompi
        == MAX_FEE_BASE_SOMPI
    )
    checks: tuple[Callable[[], object], ...] = (
        lambda: covenant_fee(MAX_FEE_BASE_SOMPI + 1),
        lambda: settlement_figures(MAX_FEE_BASE_SOMPI + 1),
        lambda: batch_voucher_digest(2, COV, 1, 1, MAX_FEE_BASE_SOMPI + 1),
        lambda: redemption_digest(2, COV, SUB, 1, MAX_FEE_BASE_SOMPI + 1),
        lambda: verify_batch(settled_sompi=MAX_FEE_BASE_SOMPI + 1, capacity_sompi=None),
    )
    for call in checks:
        with pytest.raises(CovenantError) as exc:
            call()
        assert exc.value.code == "out_of_range"


def _raw_outputs(amount: int, payee: bytes) -> list[dict[str, Any]]:
    fee = max((amount * 15 + 999) // 1000, MIN_OUT)
    return [
        {"value": amount - fee, "script": out_script(p2pk(payee))},
        {"value": fee, "script": out_script(treasury_spk())},
    ]


def test_fee_base_overflow_guard_onchain() -> None:
    top = MAX_FEE_BASE_SOMPI
    ok = {
        "inputs": [{"utxo_value": top, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": _raw_outputs(top, SELLER),
    }
    assert run(streaming, "coop_close", [DUMMY_TX_SIG, DUMMY_TX_SIG, top], streaming_ctor(), ok) is None
    over = {
        "inputs": [{"utxo_value": top + 1, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": _raw_outputs(top + 1, SELLER),
    }
    guard = "require(settled <= MAX_FEE_BASE);"
    assert run(streaming, "coop_close", [DUMMY_TX_SIG, DUMMY_TX_SIG, top + 1], streaming_ctor(), over) == guard
    tr = voucher.REDEMPTION_TAG_HASH
    digest = hashlib.sha256(
        tr + tr + b"\x02" + COV + HOLDER + (1).to_bytes(8, "little") + (top + 1).to_bytes(8, "little")
    ).digest()
    sig = sign_schnorr(digest, HOLDER_SECRET, bytes(32))
    over_v = {**over, "outputs": _raw_outputs(top + 1, SELLER)}
    assert run(voucher, "redeem", [DUMMY_TX_SIG, sig, 1, top + 1], voucher_ctor(), over_v) == (
        "require(amount <= MAX_FEE_BASE);"
    )


def test_voucher_digest_pubkeys_must_be_on_curve() -> None:
    checks: tuple[Callable[[], object], ...] = (
        lambda: transfer_digest(2, COV, NOT_ON_CURVE, SUB, CAP),
        lambda: transfer_digest(2, COV, HOLDER, NOT_ON_CURVE, CAP),
        lambda: redemption_digest(2, COV, NOT_ON_CURVE, 1, SETTLED),
    )
    for call in checks:
        with pytest.raises(CovenantError) as exc:
            call()
        assert exc.value.code == "bad_pubkey"


def test_single_active_redeemer() -> None:
    assert redeem(active_redeemer_pubkey=SUB).redeemer_pubkey == SUB
    assert redeem(active_redeemer_pubkey=SUB.hex()).delegated
    direct = {"redeemer_pubkey": HOLDER, "signature": r_sig(HOLDER, HOLDER_SECRET), "transfer": None}
    assert not redeem(**direct, active_redeemer_pubkey=HOLDER).delegated
    for overrides in ({"active_redeemer_pubkey": HOLDER}, {**direct, "active_redeemer_pubkey": SUB}):
        with pytest.raises(CovenantError) as exc:
            redeem(**overrides)
        assert exc.value.code == "redeemer_mismatch"
    with pytest.raises(CovenantError) as exc:
        redeem(active_redeemer_pubkey=NOT_ON_CURVE)
    assert exc.value.code == "bad_pubkey"


def test_policy_age_helpers_and_close_cutoff() -> None:
    assert validate_streaming_timeout(streaming.TIMEOUT_AGE_DAA) == streaming.TIMEOUT_AGE_DAA
    assert validate_voucher_expiry(voucher.EXPIRY_AGE_DAA) == voucher.EXPIRY_AGE_DAA
    assert validate_staking_unbond_age(UNBOND_AGE_DAA) == UNBOND_AGE_DAA
    validate_vault_ages(timeout_age_daa=MIN_STREAMING_TIMEOUT_AGE_DAA, unbond_age_daa=MIN_UNBOND_AGE_DAA)
    checks: tuple[Callable[[], object], ...] = (
        lambda: validate_streaming_timeout(MIN_STREAMING_TIMEOUT_AGE_DAA - 1),
        lambda: validate_voucher_expiry(MIN_VOUCHER_EXPIRY_AGE_DAA - 1),
        lambda: validate_staking_unbond_age(MIN_UNBOND_AGE_DAA - 1),
        lambda: validate_staking_unbond_age(MAX_AGE_DAA + 1),
        lambda: validate_vault_ages(expiry_age_daa=True),
    )
    for call in checks:
        with pytest.raises(CovenantError) as exc:
            call()
        assert exc.value.code == "bad_vault_age"
    assert MIN_STREAMING_TIMEOUT_AGE_DAA > CLOSE_CUTOFF_BUFFER_DAA
    assert accepting_until_age(streaming.TIMEOUT_AGE_DAA) == streaming.TIMEOUT_AGE_DAA - CLOSE_CUTOFF_BUFFER_DAA
    cutoff = streaming.TIMEOUT_AGE_DAA - CLOSE_CUTOFF_BUFFER_DAA
    assert not close_cutoff_reached(utxo_age_daa=cutoff - 1, timeout_age_daa=streaming.TIMEOUT_AGE_DAA)
    assert close_cutoff_reached(utxo_age_daa=cutoff, timeout_age_daa=streaming.TIMEOUT_AGE_DAA)
    with pytest.raises(CovenantError, match="bad_vault_age"):
        accepting_until_age(CLOSE_CUTOFF_BUFFER_DAA)
    params = get_covenant_params()
    assert params.close_cutoff_buffer_daa == CLOSE_CUTOFF_BUFFER_DAA
    assert params.max_fee_base_sompi == MAX_FEE_BASE_SOMPI
    assert params.min_stake_funding_sompi == MIN_STAKE_FUNDING_SOMPI
    assert (params.staking_state_active, params.staking_state_unbonding) == (0, 1)


# Golden P2SH regression pins (fixed constructor args): a compiler upgrade must never silently shift addresses.
GOLDEN_P2SH = {
    "streaming": (
        "ac390d016e2271a08e91b187dcb9291b9143ecb38b7a7132b641028a2fb4569d",
        "kaspatest:prwajhdzl76gl82jjn60qfquy4td8w0uj43pjmvaune0k63c94hx230uluqun",
    ),
    "staking_active": (
        "dcb7eeeadf0e8333cfa3631f16737d984e94a98d5cb9f6feca23d4d369d451ad",
        "kaspatest:pqe73572mntucdn4uvuzssx9cd2re0nmgsj3t3rsk3lczakxw7sfqfjawcmsk",
    ),
    "staking_unbonding": (
        "a900153f251c4f316b3f285cb44d9a2726ed874a4a17ce8266292b120708893e",
        "kaspatest:pqc5493rnw8j5tvw8fxcgm6n9h2gjc94a5ju0n59f9a0wq0syzexj6yqecx88",
    ),
    "voucher": (
        "aa44ad955b5bfe30e26ac8c5ff4865b638eb352d777ae617a768b57383102288",
        "kaspatest:pzuuazkquaqlhn5faqg0v5wuwqmgg224gdk4xsjjr575mtzcaul22q3ed2ttg",
    ),
}


def golden_redeem_scripts() -> dict[str, bytes]:
    return {
        "streaming": streaming.redeem_script(BUYER, SELLER, TREASURY),
        "staking_active": staking.redeem_script(BUYER, TREASURY),
        "staking_unbonding": staking.redeem_script(BUYER, TREASURY, state=STATE_UNBONDING),
        "voucher": voucher.redeem_script(BUYER, SELLER, TREASURY),
    }


def test_golden_p2sh_pins() -> None:
    for name, redeem_bytes in golden_redeem_scripts().items():
        digest, address = GOLDEN_P2SH[name]
        assert hashlib.sha256(redeem_bytes).hexdigest() == digest, name
        assert _common.p2sh_address(redeem_bytes) == address, name
        assert Address.validate(address)
