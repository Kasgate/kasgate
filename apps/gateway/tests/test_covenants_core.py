"""KasGate covenants v2 (KCOS-17, TN10 only): pins, compilation, P2SH, Python verifiers and on-chain parity.

On-chain parity uses SilverScript `debug_call` (local simulation only: no node, no funds, no broadcast). debug_call
cannot reproduce the synthetic sighash, so the "logic" sources drop the `// TXSIG` transaction-signature lines (as the
channel research harness does) and exercise every other require, including the CSFS `checkMsgSig` digests built here.
"""

import dataclasses
import hashlib
from pathlib import Path
from typing import Any

import kaspa.experimental.silverscript as silverscript
import pytest
from kaspa import Address
from pydantic import ValidationError

from app.bip340 import public_key_from_secret, sign_schnorr
from app.covenants import (
    MAX_MINER_FEE_SOMPI,
    MIN_OUT,
    MIN_STAKE_SOMPI,
    NETWORK_BYTE,
    UNBOND_AGE_DAA,
    CovenantError,
    _common,
    batch_voucher_digest,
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
    unbond_allowed,
    verify_equivocation_proof,
    verify_streaming_batch_voucher,
    verify_voucher_redemption,
    verify_voucher_transfer,
    voucher,
    voucher_address,
)
from app.covenants.staking import sign_epoch_payload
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
    streaming: "5ec27e0d4d441186fe4890b83cb1e09374be662b83d380846895f47ba8cecdfe",
    staking: "e1daf5d3932e617635501af24705e800cc5e4c84cf92c509dc910fafdda27b41",
    voucher: "6b4694f5cb81c4c54d95f160ede31ccfd32f0bf7af4f90ba2434b16c7c07dbb9",
}
EXPECTED_TAGS = {
    streaming: {"batch_close": "b7c1c244", "coop_close": "40e42997", "refund": "17a2027b"},
    staking: {"slash": "1f7136c5", "unbond": "cd116663"},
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
        [bytes(32), _common.DUMMY_SPK, NETWORK_BYTE, 1, 1, 1]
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
    with pytest.raises(CovenantError, match="P2PK"):
        staking.tn10_slash_script_public_key(p2sh)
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
    assert unbond_allowed(utxo_age_daa=36_000) and not unbond_allowed(utxo_age_daa=35_999)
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


def staking_ctor() -> list[Any]:
    return [BUYER, treasury_spk(), NETWORK_BYTE, MIN_STAKE_SOMPI, UNBOND_AGE_DAA, MAX_MINER_FEE_SOMPI]


def slash(
    *,
    sig_a: bytes | None = None,
    sig_b: bytes | None = None,
    pb: bytes = PAYLOAD_B,
    stake: int = MIN_STAKE_SOMPI,
    outputs: list[dict[str, Any]] | None = None,
) -> str | None:
    scenario = {
        "inputs": [{"utxo_value": stake, "covenant_id": COV.hex(), "sequence": 0}],
        "outputs": outputs
        if outputs is not None
        else [{"value": stake - MAX_MINER_FEE_SOMPI, "script": out_script(treasury_spk())}],
    }
    args = [sig_a or epoch_sig(PAYLOAD_A), sig_b or epoch_sig(pb), EPOCH, PAYLOAD_A, pb]
    return run(staking, "slash", args, staking_ctor(), scenario)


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


def test_staking_unbond_age() -> None:
    def unbond(age: int) -> str | None:
        scenario = {
            "inputs": [{"utxo_value": MIN_STAKE_SOMPI, "covenant_id": COV.hex(), "sequence": age}],
            "outputs": [{"value": MIN_STAKE_SOMPI - MAX_MINER_FEE_SOMPI, "script": out_script(p2pk(BUYER))}],
        }
        return run(staking, "unbond", [DUMMY_TX_SIG], staking_ctor(), scenario)

    assert unbond(UNBOND_AGE_DAA - 1) == "require(this.ageDaa >= unbond_age_daa);"
    assert unbond(UNBOND_AGE_DAA) is None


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
