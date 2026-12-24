"""Unit and adversarial fail-closed test suite for Testnet 10 kUSDT (KCC-20) L1 verification."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.pay_addresses import _KASPA_CHARSET, _kaspa_polymod
from app.settlement_verifier import (
    DEFAULT_KUSDT_TN10_MIN_DAA_DEPTH,
    KASPA_MAINNET,
    KASPA_TESTNET_10,
    KUSDT_DECIMALS,
    KUSDT_TEMPLATE_HASH_HEX,
    MAINNET_KUSDT_COVENANT_ID,
    OWNER_SCHEME_P2PK_SCHNORR,
    OWNER_SCHEME_P2SH,
    TN10_KUSDT_COVENANT_ID,
    TRESTLY_TN10_FINALITY_DAA,
    Kcc20ParseError,
    Kcc20State,
    KusdtL1Verifier,
    KusdtTxInput,
    KusdtTxOutput,
    KusdtTxRecord,
    RestKusdtTxLookup,
    SettlementVerificationError,
    WrpcKusdtUtxoChecker,
    configured_kusdt_min_daa_depth,
    decode_kaspa_merchant_owner,
    parse_rest_kusdt_tx,
)
from app.settlement_verifier.kcc20 import (
    KCC20_PREFIX,
    KCC20_SUFFIX,
    KCC20_TRANSFER_DELEGATOR_TAG,
    KCC20_TRANSFER_LEADER_TAG,
    KUSDT_TEMPLATE_HASH,
    ZERO_BYTES32,
    blake3_256,
    build_kcc20_redeem_script,
    compute_template_hash,
    decode_kcc20_state,
    encode_kcc20_state,
    kcc20_output_script_public_key,
    parse_script_pushes,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "kusdt"


def _convert_8_to_5(data: bytes) -> list[int]:
    acc = 0
    bits = 0
    out: list[int] = []
    for b in data:
        acc = (acc << 8) | b
        bits += 8
        while bits >= 5:
            bits -= 5
            out.append((acc >> bits) & 0x1F)
    if bits:
        out.append((acc << (5 - bits)) & 0x1F)
    return out


def _encode_kaspa_address(prefix: str, version: int, payload: bytes) -> str:
    """Encode a valid Kaspa Bech32 address for deterministic test fixtures."""
    five_bit = _convert_8_to_5(bytes([version]) + payload)
    checksum_input = [ord(c) & 0x1F for c in prefix] + [0] + five_bit + [0] * 8
    poly = _kaspa_polymod(checksum_input)
    checksum = [(poly >> (5 * (7 - i))) & 0x1F for i in range(8)]
    body = "".join(_KASPA_CHARSET[v] for v in five_bit + checksum)
    return f"{prefix}:{body}"


def _push_bytes(data: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b"\x00"
    if n <= 75:
        return bytes([n]) + data
    if n <= 0xFF:
        return bytes([0x4C, n]) + data
    if n <= 0xFFFF:
        return b"\x4d" + n.to_bytes(2, "little") + data
    return b"\x4e" + n.to_bytes(4, "little") + data


def _build_leader_sig_script(
    spent_state: Kcc20State,
    next_states: list[Kcc20State],
    *,
    minimal_owner_scheme_push: bool = False,
    redeem_override: bytes | None = None,
) -> str:
    amounts = b"".join(s.amount.to_bytes(8, "little") for s in next_states)
    owners = b"".join(s.owner for s in next_states)
    owner_schemes = bytes(s.owner_scheme for s in next_states)
    borrow_schemes = bytes(s.borrow_scheme for s in next_states)
    borrow_guards = b"".join(s.borrow_guard for s in next_states)
    exts = b"".join(s.extension_commitment for s in next_states)
    if minimal_owner_scheme_push and len(owner_schemes) == 1 and 1 <= owner_schemes[0] <= 16:
        owner_schemes_push = bytes([0x50 + owner_schemes[0]])
    else:
        owner_schemes_push = _push_bytes(owner_schemes)
    witness = _push_bytes(bytes([0x01]) * 65)
    redeem = redeem_override if redeem_override is not None else build_kcc20_redeem_script(spent_state)
    script = (
        _push_bytes(amounts)
        + _push_bytes(owners)
        + owner_schemes_push
        + _push_bytes(borrow_schemes)
        + _push_bytes(borrow_guards)
        + _push_bytes(exts)
        + witness
        + _push_bytes(KCC20_TRANSFER_LEADER_TAG)
        + _push_bytes(redeem)
    )
    return script.hex()


def _build_delegator_sig_script(spent_state: Kcc20State) -> str:
    witness = _push_bytes(bytes([0x02]) * 65)
    redeem = build_kcc20_redeem_script(spent_state)
    return (witness + _push_bytes(KCC20_TRANSFER_DELEGATOR_TAG) + _push_bytes(redeem)).hex()


def _build_synthetic_transfer(
    *,
    txid: str = "a" * 64,
    spent_amount: int = 5_000_000,
    next_states: list[Kcc20State],
    sompi_per_output: int = 75_000_000,
    accepting_daa: int = 100_000,
    is_accepted: bool = True,
    minimal_owner_scheme_push: bool = False,
    covenant_id: str = TN10_KUSDT_COVENANT_ID,
    authorizing_input: int = 0,
    output_spk_override: dict[int, str] | None = None,
    include_prev_outpoint_meta: bool = False,
) -> KusdtTxRecord:
    payer_pubkey = bytes.fromhex("11" * 32)
    spent_state = Kcc20State(
        template_hash=KUSDT_TEMPLATE_HASH,
        amount=spent_amount,
        owner=payer_pubkey,
        owner_scheme=OWNER_SCHEME_P2PK_SCHNORR,
        borrow_scheme=0,
        borrow_guard=ZERO_BYTES32,
        extension_commitment=ZERO_BYTES32,
    )
    spent_spk = kcc20_output_script_public_key(spent_state)
    sig_script = _build_leader_sig_script(
        spent_state,
        next_states,
        minimal_owner_scheme_push=minimal_owner_scheme_push,
    )
    tx_input = KusdtTxInput(
        index=0,
        signature_script=sig_script,
        previous_outpoint_hash="b" * 64,
        previous_outpoint_index=0,
        previous_outpoint_script_public_key=spent_spk if include_prev_outpoint_meta else None,
        previous_outpoint_covenant_id=TN10_KUSDT_COVENANT_ID if include_prev_outpoint_meta else None,
    )
    outputs: list[KusdtTxOutput] = []
    for idx, state in enumerate(next_states):
        spk = (
            output_spk_override[idx]
            if output_spk_override and idx in output_spk_override
            else kcc20_output_script_public_key(state)
        )
        out_addr = _encode_kaspa_address("kaspatest", 0x08, bytes.fromhex(spk[4:68]))
        outputs.append(
            KusdtTxOutput(
                index=idx,
                amount_sompi=sompi_per_output,
                script_public_key=spk,
                address=out_addr,
                covenant_id=covenant_id,
                covenant_authorizing_input=authorizing_input,
            )
        )
    return KusdtTxRecord(
        txid=txid,
        inputs=(tx_input,),
        outputs=tuple(outputs),
        is_accepted=is_accepted,
        accepting_block_hash="c" * 64 if is_accepted else None,
        accepting_block_daa_score=accepting_daa if is_accepted else None,
    )


class StubKusdtTxLookup:
    def __init__(
        self,
        txs: dict[str, KusdtTxRecord],
        *,
        current_daa: int = 100_050,
        network_id: str = KASPA_TESTNET_10.network_id,
    ) -> None:
        self._txs = txs
        self._current_daa = current_daa
        self._network_id = network_id

    @property
    def network_id(self) -> str:
        return self._network_id

    async def get_transaction(self, txid: str) -> KusdtTxRecord | None:
        return self._txs.get(txid)

    async def current_daa_score(self) -> int:
        return self._current_daa


class StubWrpcClient:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self._entries = entries

    async def get_utxos_by_addresses(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"entries": self._entries}


def _load_fixture_record(filename: str, *, accepting_daa: int = 200_000) -> KusdtTxRecord:
    raw = json.loads((FIXTURES_DIR / filename).read_text())
    return parse_rest_kusdt_tx(raw, expected_txid=raw["transaction_id"], accepting_block_daa_score=accepting_daa)


# ---------------------------------------------------------------------------------------------- Crypto & Codec


def test_blake3_and_kcc20_template_hash() -> None:
    assert blake3_256(b"").hex() == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    assert blake3_256(b"abc").hex() == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
    assert compute_template_hash(KCC20_PREFIX, KCC20_SUFFIX).hex() == KUSDT_TEMPLATE_HASH_HEX


def test_kcc20_state_roundtrip_and_malformed_rejection() -> None:
    state = Kcc20State(
        template_hash=KUSDT_TEMPLATE_HASH,
        amount=12_345_678,
        owner=bytes.fromhex("22" * 32),
        owner_scheme=OWNER_SCHEME_P2PK_SCHNORR,
        borrow_scheme=0,
        borrow_guard=ZERO_BYTES32,
        extension_commitment=ZERO_BYTES32,
    )
    raw = encode_kcc20_state(state)
    assert len(raw) == 145
    assert decode_kcc20_state(raw) == state

    with pytest.raises(Kcc20ParseError) as exc_len:
        decode_kcc20_state(raw[:-1])
    assert exc_len.value.code == "malformed_kcc20_state"

    bad_op = bytes([0x19]) + raw[1:]
    with pytest.raises(Kcc20ParseError) as exc_op:
        decode_kcc20_state(bad_op)
    assert exc_op.value.code == "malformed_kcc20_state"


def test_parse_script_pushes_truncation_fails_closed() -> None:
    for bad in (b"\x05\xaa\xbb", b"\x4c\x04\x01\x02", b"\x4d\x05\x00\x01", b"\x4e\x05\x00\x00\x00\x01"):
        with pytest.raises(Kcc20ParseError) as exc:
            parse_script_pushes(bad)
        assert exc.value.code == "truncated_script_push"


def test_decode_kaspa_merchant_owner_schemes() -> None:
    xonly = bytes.fromhex("33" * 32)
    p2sh_hash = bytes.fromhex("44" * 32)
    p2pk_addr = _encode_kaspa_address("kaspatest", 0x00, xonly)
    p2sh_addr = _encode_kaspa_address("kaspatest", 0x08, p2sh_hash)
    ecdsa_addr = _encode_kaspa_address("kaspatest", 0x01, bytes.fromhex("02" + "55" * 32))
    mainnet_addr = _encode_kaspa_address("kaspa", 0x00, xonly)

    assert decode_kaspa_merchant_owner(p2pk_addr) == (p2pk_addr, OWNER_SCHEME_P2PK_SCHNORR, xonly)
    assert decode_kaspa_merchant_owner(p2sh_addr) == (p2sh_addr, OWNER_SCHEME_P2SH, p2sh_hash)

    with pytest.raises(SettlementVerificationError) as exc_ecdsa:
        decode_kaspa_merchant_owner(ecdsa_addr)
    assert exc_ecdsa.value.code == "unsupported_merchant_address_type"

    with pytest.raises(SettlementVerificationError) as exc_net:
        decode_kaspa_merchant_owner(mainnet_addr)
    assert exc_net.value.code == "wrong_network"


# ---------------------------------------------------------------------------------------------- Live TN10 Fixtures


@pytest.mark.asyncio
async def test_live_fixture_plain_transfer_p2sh_and_p2pk() -> None:
    record = _load_fixture_record("transfer_p2sh_and_p2pk_021cc1bc.json", accepting_daa=200_000)
    lookup = StubKusdtTxLookup({record.txid: record}, current_daa=200_020)
    verifier = KusdtL1Verifier(lookup)

    # Output 0: P2SH (owner_scheme == 3) for 1,999,550 base units (1.999550 kUSDT)
    p2sh_owner = bytes.fromhex("cae8581dbd15425ce70aca37f0e92d12744bfd48785c771391404cb0b49ed126")
    p2sh_merchant = _encode_kaspa_address("kaspatest", 0x08, p2sh_owner)
    proof_exact = await verifier.verify(
        txid=record.txid,
        merchant_address=p2sh_merchant,
        expected_amount_units=1_999_550,
    )
    assert proof_exact.verified is True
    assert proof_exact.matched_amount_units == 1_999_550
    assert proof_exact.output_index == 0
    assert proof_exact.decimals == KUSDT_DECIMALS
    assert proof_exact.daa_depth == 20
    block = proof_exact.to_receipt_settlement_block()
    assert block == {
        "covenant_id": TN10_KUSDT_COVENANT_ID,
        "amount_units": 1_999_550,
        "decimals": 6,
        "output_index": 0,
        "txid": record.txid,
        "network": "kaspa:testnet-10",
    }

    # Overpayment is accepted and reports exact verified matched_amount_units
    proof_over = await verifier.verify(
        txid=record.txid,
        merchant_address=p2sh_merchant,
        expected_amount_units=1_000_000,
    )
    assert proof_over.verified is True
    assert proof_over.matched_amount_units == 1_999_550

    # Output 2: P2PK Schnorr (owner_scheme == 0) change output for 6,793,012,550 base units
    p2pk_merchant = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
    proof_p2pk = await verifier.verify(
        txid=record.txid,
        merchant_address=p2pk_merchant,
        expected_amount_units=6_793_012_550,
    )
    assert proof_p2pk.verified is True
    assert proof_p2pk.output_index == 2


@pytest.mark.asyncio
async def test_live_fixture_second_plain_transfer() -> None:
    record = _load_fixture_record("transfer_p2sh_06cfa69e.json", accepting_daa=200_000)
    lookup = StubKusdtTxLookup({record.txid: record}, current_daa=200_010)
    verifier = KusdtL1Verifier(lookup)
    p2pk_merchant = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
    proof = await verifier.verify(
        txid=record.txid,
        merchant_address=p2pk_merchant,
        expected_amount_units=6_792_017_650,
    )
    assert proof.verified is True
    assert proof.output_index == 2
    assert proof.daa_depth == DEFAULT_KUSDT_TN10_MIN_DAA_DEPTH


@pytest.mark.asyncio
async def test_live_fixture_merge_with_non_empty_dagdex_payload() -> None:
    record = _load_fixture_record("merge_dagdex_payload_427db3b3.json", accepting_daa=200_000)
    assert record.payload is not None and len(record.payload) > 0
    lookup = StubKusdtTxLookup({record.txid: record}, current_daa=200_050)
    verifier = KusdtL1Verifier(lookup)
    merchant = "kaspatest:qrdgprhwm807f4wr6zske9umwt559lppgyra9lsympy2jafpf8q6qy6fx6tcw"
    proof = await verifier.verify(
        txid=record.txid,
        merchant_address=merchant,
        expected_amount_units=64_284_345,
    )
    assert proof.verified is True
    assert proof.matched_amount_units == 64_284_345
    assert proof.output_index == 0


@pytest.mark.asyncio
async def test_live_fixture_varying_kas_sompi_and_nonzero_leader_index() -> None:
    record = _load_fixture_record("transfer_varying_sompi_8fef557f.json", accepting_daa=200_000)
    # Output 1 carries 0.5 KAS (50,000,000 sompi) and covenant_authorizing_input == 1
    assert record.outputs[1].amount_sompi == 50_000_000
    assert record.outputs[1].covenant_authorizing_input == 1
    lookup = StubKusdtTxLookup({record.txid: record}, current_daa=200_300)
    verifier = KusdtL1Verifier(lookup, min_daa_depth=TRESTLY_TN10_FINALITY_DAA)
    merchant_key = bytes.fromhex("a72b7c7bd530c7cc30abefe6056bf80b826c6e5bb241816bca57f7c9fe3c5421")
    merchant = _encode_kaspa_address("kaspatest", 0x00, merchant_key)
    proof = await verifier.verify(
        txid=record.txid,
        merchant_address=merchant,
        expected_amount_units=18_953_097,
    )
    assert proof.verified is True
    assert proof.matched_amount_units == 18_953_097
    assert proof.output_index == 1
    assert proof.daa_depth == TRESTLY_TN10_FINALITY_DAA


# ----------------------------------------------------------------------------------------- Synthetic & Minimal Push


@pytest.mark.asyncio
async def test_synthetic_p2pk_exact_overpayment_and_minimal_op3_p2sh() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    state = Kcc20State(
        template_hash=KUSDT_TEMPLATE_HASH,
        amount=2_500_000,
        owner=merchant_xonly,
        owner_scheme=OWNER_SCHEME_P2PK_SCHNORR,
        borrow_scheme=0,
        borrow_guard=ZERO_BYTES32,
        extension_commitment=ZERO_BYTES32,
    )
    tx = _build_synthetic_transfer(
        spent_amount=2_500_000,
        next_states=[state],
        sompi_per_output=150_000_000,
        include_prev_outpoint_meta=True,
    )
    verifier = KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}))
    proof = await verifier.verify(txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=2_000_000)
    assert proof.verified is True
    assert proof.matched_amount_units == 2_500_000

    # Single-output P2SH encoded with minimal push OP_3 (0x53)
    merchant_hash = bytes.fromhex("77" * 32)
    merchant_p2sh = _encode_kaspa_address("kaspatest", 0x08, merchant_hash)
    p2sh_state = Kcc20State(
        template_hash=KUSDT_TEMPLATE_HASH,
        amount=3_000_000,
        owner=merchant_hash,
        owner_scheme=OWNER_SCHEME_P2SH,
        borrow_scheme=0,
        borrow_guard=ZERO_BYTES32,
        extension_commitment=ZERO_BYTES32,
    )
    tx_op3 = _build_synthetic_transfer(
        spent_amount=3_000_000,
        next_states=[p2sh_state],
        minimal_owner_scheme_push=True,
    )
    verifier_op3 = KusdtL1Verifier(StubKusdtTxLookup({tx_op3.txid: tx_op3}))
    proof_op3 = await verifier_op3.verify(
        txid=tx_op3.txid,
        merchant_address=merchant_p2sh,
        expected_amount_units=3_000_000,
    )
    assert proof_op3.verified is True
    assert proof_op3.matched_amount_units == 3_000_000


# ---------------------------------------------------------------------------------------------- Adversarial Fail-Closed


@pytest.mark.asyncio
async def test_adversarial_network_and_covenant_id_gates() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    state = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2PK_SCHNORR, 0, ZERO_BYTES32, ZERO_BYTES32
    )
    tx = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state])
    verifier = KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}))

    # Mainnet covenant_id explicitly rejected on TN10
    p_main_cov = await verifier.verify(
        txid=tx.txid,
        merchant_address=merchant_p2pk,
        expected_amount_units=1_000_000,
        covenant_id=MAINNET_KUSDT_COVENANT_ID,
    )
    assert p_main_cov.verified is False
    assert p_main_cov.failure_reason == "mainnet_covenant_rejected"

    # Arbitrary unknown covenant_id rejected
    p_bad_cov = await verifier.verify(
        txid=tx.txid,
        merchant_address=merchant_p2pk,
        expected_amount_units=1_000_000,
        covenant_id="f" * 64,
    )
    assert p_bad_cov.verified is False
    assert p_bad_cov.failure_reason == "invalid_covenant_id"

    # Mainnet & non-TN10 networks fail closed
    for bad_net in ("kaspa:mainnet", "mainnet", "testnet-11"):
        p_net = await verifier.verify(
            txid=tx.txid,
            merchant_address=merchant_p2pk,
            expected_amount_units=1_000_000,
            network=bad_net,
        )
        assert p_net.verified is False
        assert p_net.failure_reason == "unsupported_network"

    # Lookup claiming mainnet fails closed
    v_main_lookup = KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}, network_id=KASPA_MAINNET.network_id))
    p_lookup_net = await v_main_lookup.verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_lookup_net.verified is False
    assert p_lookup_net.failure_reason == "unsupported_network"


@pytest.mark.asyncio
async def test_adversarial_template_leader_and_next_states() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    state = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2PK_SCHNORR, 0, ZERO_BYTES32, ZERO_BYTES32
    )
    tx_base = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state])

    # 1. Wrong template hash (tampered suffix byte)
    bad_redeem = KCC20_PREFIX + encode_kcc20_state(state) + (bytes([KCC20_SUFFIX[0] ^ 0xFF]) + KCC20_SUFFIX[1:])
    bad_sig = _build_leader_sig_script(state, [state], redeem_override=bad_redeem)
    tx_bad_tmpl = KusdtTxRecord(
        txid=tx_base.txid,
        inputs=(KusdtTxInput(index=0, signature_script=bad_sig),),
        outputs=tx_base.outputs,
        is_accepted=True,
        accepting_block_hash=tx_base.accepting_block_hash,
        accepting_block_daa_score=tx_base.accepting_block_daa_score,
    )
    p_tmpl = await KusdtL1Verifier(StubKusdtTxLookup({tx_bad_tmpl.txid: tx_bad_tmpl})).verify(
        txid=tx_bad_tmpl.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_tmpl.verified is False
    assert p_tmpl.failure_reason == "wrong_template_hash"

    # 2. Missing leader (only delegator input)
    tx_no_leader = KusdtTxRecord(
        txid=tx_base.txid,
        inputs=(KusdtTxInput(index=0, signature_script=_build_delegator_sig_script(state)),),
        outputs=tx_base.outputs,
        is_accepted=True,
        accepting_block_hash=tx_base.accepting_block_hash,
        accepting_block_daa_score=tx_base.accepting_block_daa_score,
    )
    p_no_leader = await KusdtL1Verifier(StubKusdtTxLookup({tx_no_leader.txid: tx_no_leader})).verify(
        txid=tx_no_leader.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_no_leader.verified is False
    assert p_no_leader.failure_reason == "missing_leader_input"

    # 3. Multiple leaders
    tx_two_leaders = KusdtTxRecord(
        txid=tx_base.txid,
        inputs=(tx_base.inputs[0], KusdtTxInput(index=1, signature_script=tx_base.inputs[0].signature_script)),
        outputs=tx_base.outputs,
        is_accepted=True,
        accepting_block_hash=tx_base.accepting_block_hash,
        accepting_block_daa_score=tx_base.accepting_block_daa_score,
    )
    p_two = await KusdtL1Verifier(StubKusdtTxLookup({tx_two_leaders.txid: tx_two_leaders})).verify(
        txid=tx_two_leaders.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_two.verified is False
    assert p_two.failure_reason == "multiple_leader_inputs"

    # 4. Malformed next_states (only 2 pushes before tag + redeem)
    redeem = build_kcc20_redeem_script(state)
    malformed_sig = (
        _push_bytes(bytes(8)) + _push_bytes(bytes(32)) + _push_bytes(KCC20_TRANSFER_LEADER_TAG) + _push_bytes(redeem)
    ).hex()
    tx_malformed = KusdtTxRecord(
        txid=tx_base.txid,
        inputs=(KusdtTxInput(index=0, signature_script=malformed_sig),),
        outputs=tx_base.outputs,
        is_accepted=True,
        accepting_block_hash=tx_base.accepting_block_hash,
        accepting_block_daa_score=tx_base.accepting_block_daa_score,
    )
    p_mal = await KusdtL1Verifier(StubKusdtTxLookup({tx_malformed.txid: tx_malformed})).verify(
        txid=tx_malformed.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_mal.verified is False
    assert p_mal.failure_reason == "malformed_next_states"

    # 5. Output P2SH mismatch
    tx_p2sh_bad = _build_synthetic_transfer(
        spent_amount=1_000_000, next_states=[state], output_spk_override={0: "aa20" + "00" * 32 + "87"}
    )
    p_p2sh = await KusdtL1Verifier(StubKusdtTxLookup({tx_p2sh_bad.txid: tx_p2sh_bad})).verify(
        txid=tx_p2sh_bad.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_p2sh.verified is False
    assert p_p2sh.failure_reason == "output_p2sh_mismatch"

    # 6. Authorizing input mismatch
    tx_auth_bad = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state], authorizing_input=1)
    p_auth = await KusdtL1Verifier(StubKusdtTxLookup({tx_auth_bad.txid: tx_auth_bad})).verify(
        txid=tx_auth_bad.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_auth.verified is False
    assert p_auth.failure_reason == "authorizing_input_mismatch"


@pytest.mark.asyncio
async def test_adversarial_borrow_extension_and_scheme_mismatch() -> None:
    merchant_xonly = bytes.fromhex("88" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    merchant_p2sh = _encode_kaspa_address("kaspatest", 0x08, merchant_xonly)

    # 1. Non-zero borrow_scheme
    s_bs = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2PK_SCHNORR, 1, ZERO_BYTES32, ZERO_BYTES32
    )
    tx_bs = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[s_bs])
    p_bs = await KusdtL1Verifier(StubKusdtTxLookup({tx_bs.txid: tx_bs})).verify(
        txid=tx_bs.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_bs.verified is False
    assert p_bs.failure_reason == "nonzero_borrow_scheme"

    # 2. Non-zero borrow_guard
    s_bg = Kcc20State(
        KUSDT_TEMPLATE_HASH,
        1_000_000,
        merchant_xonly,
        OWNER_SCHEME_P2PK_SCHNORR,
        0,
        bytes.fromhex("01" * 32),
        ZERO_BYTES32,
    )
    tx_bg = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[s_bg])
    p_bg = await KusdtL1Verifier(StubKusdtTxLookup({tx_bg.txid: tx_bg})).verify(
        txid=tx_bg.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_bg.verified is False
    assert p_bg.failure_reason == "nonzero_borrow_guard"

    # 3. Non-zero extension_commitment
    s_ext = Kcc20State(
        KUSDT_TEMPLATE_HASH,
        1_000_000,
        merchant_xonly,
        OWNER_SCHEME_P2PK_SCHNORR,
        0,
        ZERO_BYTES32,
        bytes.fromhex("02" * 32),
    )
    tx_ext = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[s_ext])
    p_ext = await KusdtL1Verifier(StubKusdtTxLookup({tx_ext.txid: tx_ext})).verify(
        txid=tx_ext.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_ext.verified is False
    assert p_ext.failure_reason == "nonzero_extension_commitment"

    # 4. Scheme 3 rejected for P2PK merchant address
    s_p2sh = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2SH, 0, ZERO_BYTES32, ZERO_BYTES32
    )
    tx_p2sh = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[s_p2sh])
    p_mm1 = await KusdtL1Verifier(StubKusdtTxLookup({tx_p2sh.txid: tx_p2sh})).verify(
        txid=tx_p2sh.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_mm1.verified is False
    assert p_mm1.failure_reason == "owner_scheme_mismatch"

    # 5. Scheme 0 rejected for P2SH merchant address
    s_p2pk = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2PK_SCHNORR, 0, ZERO_BYTES32, ZERO_BYTES32
    )
    tx_p2pk = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[s_p2pk])
    p_mm2 = await KusdtL1Verifier(StubKusdtTxLookup({tx_p2pk.txid: tx_p2pk})).verify(
        txid=tx_p2pk.txid, merchant_address=merchant_p2sh, expected_amount_units=1_000_000
    )
    assert p_mm2.verified is False
    assert p_mm2.failure_reason == "owner_scheme_mismatch"


@pytest.mark.asyncio
async def test_adversarial_underpayment_unaccepted_depth_and_wrpc_utxo(monkeypatch: pytest.MonkeyPatch) -> None:
    merchant_xonly = bytes.fromhex("99" * 32)
    other_xonly = bytes.fromhex("aa" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    other_p2pk = _encode_kaspa_address("kaspatest", 0x00, other_xonly)
    state = Kcc20State(
        KUSDT_TEMPLATE_HASH, 1_000_000, merchant_xonly, OWNER_SCHEME_P2PK_SCHNORR, 0, ZERO_BYTES32, ZERO_BYTES32
    )
    tx = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state], accepting_daa=100_000)

    # Wrong recipient
    p_wrong = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx})).verify(
        txid=tx.txid, merchant_address=other_p2pk, expected_amount_units=1_000_000
    )
    assert p_wrong.verified is False
    assert p_wrong.failure_reason == "no_matching_output"

    # Underpayment
    p_under = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx})).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_001
    )
    assert p_under.verified is False
    assert p_under.failure_reason == "underpaid"
    assert p_under.matched_amount_units == 1_000_000

    # Unaccepted tx
    tx_unacc = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state], is_accepted=False)
    p_unacc = await KusdtL1Verifier(StubKusdtTxLookup({tx_unacc.txid: tx_unacc})).verify(
        txid=tx_unacc.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_unacc.verified is False
    assert p_unacc.failure_reason == "tx_not_accepted"

    # Low DAA depth
    p_low_daa = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}, current_daa=100_009)).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_low_daa.verified is False
    assert p_low_daa.failure_reason == "insufficient_daa_depth"
    assert p_low_daa.daa_depth == 9

    # Env var KUSDT_TN10_MIN_DAA_DEPTH
    monkeypatch.setenv("KUSDT_TN10_MIN_DAA_DEPTH", "300")
    assert configured_kusdt_min_daa_depth() == 300
    monkeypatch.setenv("KUSDT_TN10_MIN_DAA_DEPTH", "not-a-number")
    with pytest.raises(SettlementVerificationError) as exc_env:
        configured_kusdt_min_daa_depth()
    assert exc_env.value.code == "invalid_min_daa_depth"
    monkeypatch.delenv("KUSDT_TN10_MIN_DAA_DEPTH", raising=False)

    # Optional wRPC UTXO check: unspent + matching covenantId passes
    good_utxo = WrpcKusdtUtxoChecker(
        StubWrpcClient(
            [
                {
                    "outpoint": {"transactionId": tx.txid, "index": 0},
                    "utxoEntry": {"covenantId": TN10_KUSDT_COVENANT_ID},
                }
            ]
        )
    )
    p_utxo_ok = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}), utxo_checker=good_utxo).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_utxo_ok.verified is True
    assert p_utxo_ok.utxo_unspent_checked is True

    # Optional wRPC UTXO check: spent / missing fails closed
    empty_utxo = WrpcKusdtUtxoChecker(StubWrpcClient([]))
    p_utxo_spent = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}), utxo_checker=empty_utxo).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_utxo_spent.verified is False
    assert p_utxo_spent.failure_reason == "utxo_not_unspent_or_wrong_covenant"

    # Optional wRPC UTXO check: wrong covenantId fails closed
    wrong_cov_utxo = WrpcKusdtUtxoChecker(
        StubWrpcClient(
            [
                {
                    "outpoint": {"transactionId": tx.txid, "index": 0},
                    "utxoEntry": {"covenantId": MAINNET_KUSDT_COVENANT_ID},
                }
            ]
        )
    )
    p_utxo_cov = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}), utxo_checker=wrong_cov_utxo).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert p_utxo_cov.verified is False
    assert p_utxo_cov.failure_reason == "utxo_not_unspent_or_wrong_covenant"


@pytest.mark.asyncio
async def test_rest_kusdt_tx_lookup_tn10_only() -> None:
    with pytest.raises(SettlementVerificationError) as exc_net:
        RestKusdtTxLookup(network="kaspa:mainnet")
    assert exc_net.value.code == "unsupported_network"

    fixture_raw = json.loads((FIXTURES_DIR / "transfer_p2sh_and_p2pk_021cc1bc.json").read_text())
    txid = fixture_raw["transaction_id"]
    block_hash = fixture_raw["accepting_block_hash"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info/blockdag":
            return httpx.Response(200, json={"networkName": "kaspa-testnet-10", "virtualDaaScore": "200050"})
        if request.url.path == f"/transactions/{txid}":
            assert request.url.params.get("inputs") == "true"
            assert request.url.params.get("outputs") == "true"
            return httpx.Response(200, json=fixture_raw)
        if request.url.path == f"/blocks/{block_hash}":
            return httpx.Response(200, json={"header": {"daaScore": "200000"}, "verboseData": {"hash": block_hash}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        lookup = RestKusdtTxLookup(base_url="https://api-tn10.kaspa.org", client=client)
        rec = await lookup.get_transaction(txid)
        assert rec is not None
        assert rec.txid == txid
        assert rec.accepting_block_daa_score == 200_000
        assert await lookup.current_daa_score() == 200_050

        # Verify full end-to-end with RestKusdtTxLookup
        verifier = KusdtL1Verifier(lookup)
        p2pk_merchant = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
        proof = await verifier.verify(
            txid=txid,
            merchant_address=p2pk_merchant,
            expected_amount_units=6_793_012_550,
        )
        assert proof.verified is True
        assert proof.daa_depth == 50


# ---------------------------------------------------------------------------------------------- Round 2 regressions


def _merchant_p2pk_state(amount: int = 1_000_000, owner: bytes = bytes.fromhex("66" * 32)) -> Kcc20State:
    return Kcc20State(KUSDT_TEMPLATE_HASH, amount, owner, OWNER_SCHEME_P2PK_SCHNORR, 0, ZERO_BYTES32, ZERO_BYTES32)


@pytest.mark.asyncio
async def test_round2_duplicate_output_index_double_count_poc_rejected() -> None:
    """05 PoC: output index 0 duplicated twice against a 2-entry next_states array must not double count."""
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    state = _merchant_p2pk_state(1_000_000, merchant_xonly)
    tx = _build_synthetic_transfer(spent_amount=2_000_000, next_states=[state, state])
    assert [out.index for out in tx.outputs] == [0, 1]
    poc = replace(tx, outputs=(tx.outputs[0], replace(tx.outputs[1], index=0)))

    proof = await KusdtL1Verifier(StubKusdtTxLookup({poc.txid: poc})).verify(
        txid=poc.txid, merchant_address=merchant_p2pk, expected_amount_units=2_000_000
    )
    assert proof.verified is False
    assert proof.failure_reason == "duplicate_output_index"
    assert proof.matched_output_indices == ()

    # Control: the same transfer with distinct indices verifies and sums both outputs.
    ok = await KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx})).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=2_000_000
    )
    assert ok.verified is True
    assert ok.matched_output_indices == (0, 1)


@pytest.mark.asyncio
async def test_round2_duplicate_input_index_rejected_in_verify() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    state = _merchant_p2pk_state(1_000_000, merchant_xonly)
    tx = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[state])
    fee_input = KusdtTxInput(index=1, signature_script=_push_bytes(bytes([0x03]) * 65).hex())
    dup = replace(tx, inputs=(*tx.inputs, fee_input, replace(fee_input, signature_script="")))
    proof = await KusdtL1Verifier(StubKusdtTxLookup({dup.txid: dup})).verify(
        txid=dup.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert proof.verified is False
    assert proof.failure_reason == "duplicate_input_index"

    bad_index = replace(tx, inputs=(replace(tx.inputs[0], index=True),))  # type: ignore[arg-type]
    proof_bad = await KusdtL1Verifier(StubKusdtTxLookup({bad_index.txid: bad_index})).verify(
        txid=bad_index.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert proof_bad.verified is False
    assert proof_bad.failure_reason == "malformed_tx_record"


def test_round2_rest_parser_rejects_duplicate_indices() -> None:
    raw = json.loads((FIXTURES_DIR / "transfer_p2sh_and_p2pk_021cc1bc.json").read_text())
    txid = raw["transaction_id"]
    assert parse_rest_kusdt_tx(raw, expected_txid=txid, accepting_block_daa_score=200_000).txid == txid

    dup_out = json.loads(json.dumps(raw))
    dup_out["outputs"].append({**dup_out["outputs"][0]})
    with pytest.raises(SettlementVerificationError) as exc_out:
        parse_rest_kusdt_tx(dup_out, expected_txid=txid, accepting_block_daa_score=200_000)
    assert exc_out.value.code == "malformed_reply"

    dup_in = json.loads(json.dumps(raw))
    dup_in["inputs"].append({**dup_in["inputs"][1], "index": 1})
    with pytest.raises(SettlementVerificationError) as exc_in:
        parse_rest_kusdt_tx(dup_in, expected_txid=txid, accepting_block_daa_score=200_000)
    assert exc_in.value.code == "malformed_reply"


@pytest.mark.asyncio
async def test_round2_non_string_covenant_id_fails_closed() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    tx = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[_merchant_p2pk_state()])
    verifier = KusdtL1Verifier(StubKusdtTxLookup({tx.txid: tx}))
    for bad in (123, b"a1d9", ["x"], True, 1.5):
        proof = await verifier.verify(
            txid=tx.txid,
            merchant_address=merchant_p2pk,
            expected_amount_units=1_000_000,
            covenant_id=bad,  # type: ignore[arg-type]
        )
        assert proof.verified is False
        assert proof.failure_reason == "invalid_covenant_id"


def test_round2_encode_kcc20_state_rejects_bool() -> None:
    base = _merchant_p2pk_state()
    for field in ("amount", "owner_scheme", "borrow_scheme"):
        for value in (True, False):
            with pytest.raises(Kcc20ParseError) as exc:
                encode_kcc20_state(replace(base, **{field: value}))
            assert exc.value.code == "invalid_state"
    assert len(encode_kcc20_state(base)) == 145


class DaaStubKusdtTxLookup(StubKusdtTxLookup):
    def __init__(self, txs: dict[str, KusdtTxRecord], current: Any) -> None:
        super().__init__(txs)
        self._current = current

    async def current_daa_score(self) -> int:
        return self._current  # type: ignore[no-any-return]


@pytest.mark.asyncio
async def test_round2_bool_and_out_of_range_daa_scores_fail_closed() -> None:
    merchant_xonly = bytes.fromhex("66" * 32)
    merchant_p2pk = _encode_kaspa_address("kaspatest", 0x00, merchant_xonly)
    tx = _build_synthetic_transfer(spent_amount=1_000_000, next_states=[_merchant_p2pk_state()], accepting_daa=100_000)

    for bad_accepting in (True, False, -1, (1 << 64), "100000", 100_000.0):
        bad_tx = replace(tx, accepting_block_daa_score=bad_accepting)
        proof = await KusdtL1Verifier(DaaStubKusdtTxLookup({tx.txid: bad_tx}, 200_000)).verify(
            txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
        )
        assert proof.verified is False, bad_accepting
        assert proof.failure_reason == "malformed_daa_score", bad_accepting

    for bad_current in (True, -5, (1 << 64) + 1, "200000"):
        proof = await KusdtL1Verifier(DaaStubKusdtTxLookup({tx.txid: tx}, bad_current)).verify(
            txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
        )
        assert proof.verified is False, bad_current
        assert proof.failure_reason == "malformed_daa_score", bad_current

    ok = await KusdtL1Verifier(DaaStubKusdtTxLookup({tx.txid: tx}, 100_010)).verify(
        txid=tx.txid, merchant_address=merchant_p2pk, expected_amount_units=1_000_000
    )
    assert ok.verified is True


class RecordingWrpcClient:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self._entries = entries
        self.requested: list[list[str]] = []

    async def get_utxos_by_addresses(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requested.append(list(request["addresses"]))
        return {"entries": self._entries}


def test_round2_p2sh_address_derivation_matches_live_fixtures() -> None:
    from app.settlement_verifier.kusdt_l1 import p2sh_address_from_script_public_key

    seen = 0
    for path in sorted(FIXTURES_DIR.glob("*.json")):
        for out in json.loads(path.read_text())["outputs"]:
            if out["script_public_key"].startswith("aa20"):
                assert p2sh_address_from_script_public_key(out["script_public_key"]) == out["script_public_key_address"]
                seen += 1
    assert seen >= 8
    assert p2sh_address_from_script_public_key("20" + "11" * 32 + "ac") is None
    assert p2sh_address_from_script_public_key(None) is None


@pytest.mark.asyncio
async def test_round2_wrpc_check_uses_address_derived_from_script_not_rest_address() -> None:
    record = _load_fixture_record("transfer_p2sh_and_p2pk_021cc1bc.json", accepting_daa=200_000)
    true_address = (
        record.outputs[2].script_public_key_address
        if hasattr(record.outputs[2], "script_public_key_address")
        else record.outputs[2].address
    )
    merchant = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
    poisoned_address = record.outputs[0].address
    assert poisoned_address != true_address
    poisoned = replace(
        record,
        outputs=tuple(
            replace(out, address=poisoned_address) if out.index == 2 else replace(out, address="")
            for out in record.outputs
        ),
    )
    entries = [
        {"outpoint": {"transactionId": record.txid, "index": 2}, "utxoEntry": {"covenantId": TN10_KUSDT_COVENANT_ID}}
    ]
    client = RecordingWrpcClient(entries)
    verifier = KusdtL1Verifier(
        StubKusdtTxLookup({record.txid: poisoned}, current_daa=200_050),
        utxo_checker=WrpcKusdtUtxoChecker(client),
    )
    proof = await verifier.verify(txid=record.txid, merchant_address=merchant, expected_amount_units=6_793_012_550)
    assert proof.verified is True
    assert proof.output_index == 2
    assert proof.utxo_unspent_checked is True
    assert client.requested == [[true_address]]
