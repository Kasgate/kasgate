"""Wave 4B (PR-4B-2): offline unit + red-team tests for app.settlement_verifier.

Covers the atomic 2-output Kaspa L1 verifier (split-tx bypass, underpaid outputs, fee floor, network prefixes,
deposit/treasury aliasing, acceptance / DAA depth, malformed replies, engine + REST adapters) and the destination-chain
verifiers (Base USDC, TRC20 USDT, mock): reverted txs, spoofed token contracts, re-orged logs, dirty address topics,
wrong recipients, underpayment, confirmations and exact 6-decimal arithmetic. No test touches a network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

import httpx
import pytest
from kaspa import Address, PrivateKey, pay_to_address_script

from app.payments import RpcUnavailableError
from app.settlement_verifier import (
    BASE_USDC_CONTRACT,
    ERC20_TRANSFER_TOPIC0,
    FEE_FLOOR_SOMPI,
    MAX_SWAP_INPUT_SOMPI,
    TRON_USDT_CONTRACT,
    BaseUsdcVerifier,
    DestinationArrivalProof,
    DestinationVerifier,
    HttpxJsonRpcTransport,
    HttpxTronTransport,
    KaspaEngineTxLookup,
    KaspaL1SettlementVerifier,
    KaspaTxLookup,
    KaspaTxOutput,
    KaspaTxRecord,
    L1SettlementProof,
    MockDestinationVerifier,
    RestKaspaTxLookup,
    SettlementVerificationError,
    TronUsdtVerifier,
    atomic_to_usdc_decimal,
    default_protocol_fee_sompi,
    usdc_decimal_to_atomic,
    verify_atomic_l1_settlement,
)
from app.settlement_verifier._common import tron_address_hex, tron_log_address_hex

# ============================================================================================ Kaspa L1 fixtures

DEP_TN = PrivateKey("11" * 32).to_address("testnet").to_string()
TRE_TN = PrivateKey("22" * 32).to_address("testnet").to_string()
CHANGE_TN = PrivateKey("33" * 32).to_address("testnet").to_string()
DEP_MAIN = PrivateKey("11" * 32).to_address("mainnet").to_string()
TRE_MAIN = PrivateKey("22" * 32).to_address("mainnet").to_string()
TXID_A = "a1" * 32
TXID_B = "b2" * 32
BLOCK_HASH = "c3" * 32
DAA = 1_000_000
SWAP = 2_000_000_000  # 20 KAS -> fee 30_000_000 (1.5 %)
FEE = 30_000_000


def _script(address: str) -> str:
    return str(pay_to_address_script(Address(address)).script).lower()


def _out(index: int, address: str, amount: int, *, script: str | None | bool = True) -> KaspaTxOutput:
    spk = _script(address) if script is True else (None if script is False else script)
    return KaspaTxOutput(index=index, amount_sompi=amount, address=address, script_public_key=spk)  # type: ignore[arg-type]


def _record(
    outputs: Sequence[tuple[str, int]] | Sequence[KaspaTxOutput],
    *,
    txid: str = TXID_A,
    accepted: bool = True,
    block_hash: str | None = BLOCK_HASH,
    daa: int | None = DAA,
) -> KaspaTxRecord:
    outs = tuple(o if isinstance(o, KaspaTxOutput) else _out(i, o[0], o[1]) for i, o in enumerate(outputs))
    return KaspaTxRecord(txid=txid, outputs=outs, is_accepted=accepted, accepting_block_hash=block_hash, daa_score=daa)


class FakeLookup:
    def __init__(
        self,
        records: dict[str, KaspaTxRecord] | None = None,
        *,
        network_id: str = "kaspa:testnet-10",
        virtual: int = DAA + 100,
        error: BaseException | None = None,
        delay: float = 0.0,
    ) -> None:
        self.records = records or {}
        self._network_id = network_id
        self.virtual = virtual
        self.error = error
        self.delay = delay
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    @property
    def network_id(self) -> str:
        return self._network_id

    async def get_transaction(self, txid: str, *, addresses: Sequence[str]) -> KaspaTxRecord | None:
        self.calls.append((txid, tuple(addresses)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.records.get(txid)

    async def virtual_daa_score(self) -> int:
        return self.virtual


async def _verify(lookup: Any, *, network: str = "kaspa:testnet-10", **overrides: Any) -> L1SettlementProof:
    kwargs: dict[str, Any] = {
        "buyer_kas_txid": TXID_A,
        "swap_deposit_address": DEP_TN if network == "kaspa:testnet-10" else DEP_MAIN,
        "treasury_address": TRE_TN if network == "kaspa:testnet-10" else TRE_MAIN,
        "expected_swap_input_sompi": SWAP,
    }
    kwargs.update(overrides)
    return await KaspaL1SettlementVerifier(lookup, network=network).verify(**kwargs)


def _ok_lookup(*outputs: tuple[str, int], **kw: Any) -> FakeLookup:
    return FakeLookup({TXID_A: _record(outputs or [(DEP_TN, SWAP), (TRE_TN, FEE)], **kw)})


# ============================================================================================ fee helper


@pytest.mark.parametrize(
    ("swap", "fee"),
    [
        (1, FEE_FLOOR_SOMPI),
        (1_000_000_000, FEE_FLOOR_SOMPI),  # 1.5 % = 15_000_000 < floor
        (1_333_333_333, FEE_FLOOR_SOMPI),  # exactly 19_999_999.995 -> ceil 20_000_000
        (1_333_333_400, 20_000_001),  # 20_000_001 after ceil
        (SWAP, FEE),
        (2_000_000_001, 30_000_001),  # ceil, never floor
        (100_000_000_000, 1_500_000_000),
    ],
)
def test_default_protocol_fee_floor_and_ceil(swap: int, fee: int) -> None:
    assert default_protocol_fee_sompi(swap) == fee


def test_default_protocol_fee_upper_bound_matches_int64_guard() -> None:
    assert MAX_SWAP_INPUT_SOMPI == ((1 << 63) - 1 - 999) // 15
    assert MAX_SWAP_INPUT_SOMPI * 15 + 999 <= (1 << 63) - 1
    assert default_protocol_fee_sompi(MAX_SWAP_INPUT_SOMPI) > FEE_FLOOR_SOMPI


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "100", None, MAX_SWAP_INPUT_SOMPI + 1, 1 << 80])
def test_default_protocol_fee_rejects_bad_input(bad: Any) -> None:
    with pytest.raises(SettlementVerificationError):
        default_protocol_fee_sompi(bad)


# ============================================================================================ L1 happy paths


async def test_l1_happy_exact_outputs_tn10() -> None:
    proof = await _verify(_ok_lookup())
    assert proof == L1SettlementProof(
        buyer_kas_txid=TXID_A,
        swap_output_sompi=SWAP,
        fee_output_sompi=FEE,
        accepting_block_hash=BLOCK_HASH,
        daa_score=DAA,
        verified=True,
        failure_reason=None,
    )
    assert proof.raise_for_failure() is proof


async def test_l1_happy_overpaid_outputs_and_change() -> None:
    lookup = _ok_lookup((CHANGE_TN, 5), (DEP_TN, SWAP + 7), (TRE_TN, FEE + 9))
    proof = await _verify(lookup)
    assert proof.verified and proof.swap_output_sompi == SWAP + 7 and proof.fee_output_sompi == FEE + 9


async def test_l1_multiple_outputs_to_same_address_are_summed() -> None:
    lookup = _ok_lookup((DEP_TN, SWAP // 2), (TRE_TN, FEE - 1), (DEP_TN, SWAP // 2), (TRE_TN, 1))
    proof = await _verify(lookup)
    assert proof.verified and proof.swap_output_sompi == SWAP and proof.fee_output_sompi == FEE


async def test_l1_happy_mainnet() -> None:
    lookup = FakeLookup({TXID_A: _record([(DEP_MAIN, SWAP), (TRE_MAIN, FEE)])}, network_id="kaspa:mainnet")
    proof = await _verify(lookup, network="kaspa:mainnet")
    assert proof.verified, proof.failure_reason


async def test_l1_small_swap_requires_fee_floor() -> None:
    small = 100_000_000  # 1 KAS: 1.5 % = 1_500_000, floor 20_000_000 applies
    lookup = _ok_lookup((DEP_TN, small), (TRE_TN, 1_500_000))
    proof = await _verify(lookup, expected_swap_input_sompi=small)
    assert not proof.verified and proof.failure_reason == "underpaid_fee_output"
    lookup = _ok_lookup((DEP_TN, small), (TRE_TN, FEE_FLOOR_SOMPI))
    assert (await _verify(lookup, expected_swap_input_sompi=small)).verified


async def test_l1_large_swap_requires_ceil_fee() -> None:
    swap = 2_000_000_001
    assert not (
        await _verify(_ok_lookup((DEP_TN, swap), (TRE_TN, 30_000_000)), expected_swap_input_sompi=swap)
    ).verified
    assert (await _verify(_ok_lookup((DEP_TN, swap), (TRE_TN, 30_000_001)), expected_swap_input_sompi=swap)).verified


async def test_l1_explicit_fee_higher_than_floor_is_enforced() -> None:
    proof = await _verify(_ok_lookup(), expected_protocol_fee_sompi=FEE + 1)
    assert proof.failure_reason == "underpaid_fee_output"


async def test_l1_explicit_fee_below_protocol_minimum_rejected() -> None:
    proof = await _verify(_ok_lookup(), expected_protocol_fee_sompi=FEE - 1)
    assert proof.failure_reason == "fee_below_protocol_minimum"


# ============================================================================================ L1 red team


async def test_l1_split_tx_bypass_both_halves_rejected() -> None:
    lookup = FakeLookup(
        {
            TXID_A: _record([(DEP_TN, SWAP), (CHANGE_TN, 1)], txid=TXID_A),
            TXID_B: _record([(TRE_TN, FEE), (CHANGE_TN, 1)], txid=TXID_B),
        }
    )
    proof_a = await _verify(lookup, buyer_kas_txid=TXID_A)
    proof_b = await _verify(lookup, buyer_kas_txid=TXID_B)
    assert (proof_a.verified, proof_a.failure_reason) == (False, "missing_fee_output")
    assert (proof_b.verified, proof_b.failure_reason) == (False, "missing_swap_output")


async def test_l1_underpaid_swap_output() -> None:
    proof = await _verify(_ok_lookup((DEP_TN, SWAP - 1), (TRE_TN, FEE)))
    assert (proof.verified, proof.failure_reason, proof.swap_output_sompi) == (False, "underpaid_swap_output", SWAP - 1)


async def test_l1_underpaid_fee_output_by_one_sompi() -> None:
    proof = await _verify(_ok_lookup((DEP_TN, SWAP), (TRE_TN, FEE - 1)))
    assert (proof.verified, proof.failure_reason) == (False, "underpaid_fee_output")


async def test_l1_fee_paid_to_deposit_does_not_count_as_fee() -> None:
    proof = await _verify(_ok_lookup((DEP_TN, SWAP + FEE)))
    assert proof.failure_reason == "missing_fee_output"


@pytest.mark.parametrize(
    ("network", "deposit", "treasury"),
    [
        ("kaspa:testnet-10", DEP_MAIN, TRE_TN),
        ("kaspa:testnet-10", DEP_TN, TRE_MAIN),
        ("kaspa:mainnet", DEP_TN, TRE_MAIN),
        ("kaspa:mainnet", DEP_MAIN, TRE_TN),
    ],
)
async def test_l1_wrong_network_prefix(network: str, deposit: str, treasury: str) -> None:
    lookup = FakeLookup(network_id=network)
    proof = await _verify(lookup, network=network, swap_deposit_address=deposit, treasury_address=treasury)
    assert (proof.verified, proof.failure_reason) == (False, "wrong_network")
    assert lookup.calls == []


async def test_l1_lookup_on_other_network_rejected() -> None:
    lookup = FakeLookup({TXID_A: _record([(DEP_TN, SWAP), (TRE_TN, FEE)])}, network_id="kaspa:mainnet")
    assert (await _verify(lookup)).failure_reason == "network_mismatch"


async def test_l1_identical_deposit_and_treasury_rejected() -> None:
    lookup = _ok_lookup((DEP_TN, SWAP + FEE))
    proof = await _verify(lookup, treasury_address=DEP_TN)
    assert (proof.verified, proof.failure_reason) == (False, "deposit_equals_treasury")
    assert lookup.calls == []


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("swap_deposit_address", DEP_TN[:-1] + ("q" if DEP_TN[-1] != "q" else "p"), "invalid_swap_deposit_address"),
        ("swap_deposit_address", DEP_TN.upper(), "invalid_swap_deposit_address"),
        ("treasury_address", "kaspatest:", "invalid_treasury_address"),
        ("treasury_address", "bitcoin:" + TRE_TN.split(":")[1], "invalid_treasury_address"),
        ("treasury_address", 42, "invalid_treasury_address"),
        ("swap_deposit_address", " " + DEP_TN, "invalid_swap_deposit_address"),
    ],
)
async def test_l1_invalid_addresses(field: str, value: Any, reason: str) -> None:
    assert (await _verify(_ok_lookup(), **{field: value})).failure_reason == reason


async def test_l1_unaccepted_tx_rejected() -> None:
    proof = await _verify(_ok_lookup(accepted=False))
    assert (proof.verified, proof.failure_reason) == (False, "tx_not_accepted")


@pytest.mark.parametrize("block_hash", [None, "", "zz" * 32, "C3" * 32 + "00", "c3" * 31])
async def test_l1_missing_or_malformed_accepting_block_hash(block_hash: str | None) -> None:
    proof = await _verify(_ok_lookup(block_hash=block_hash))
    assert proof.failure_reason == "missing_accepting_block_hash"


async def test_l1_missing_daa_score_rejected() -> None:
    assert (await _verify(_ok_lookup(daa=None))).failure_reason == "missing_daa_score"


async def test_l1_min_daa_score() -> None:
    assert (await _verify(_ok_lookup(), min_daa_score=DAA + 1)).failure_reason == "daa_score_too_low"
    assert (await _verify(_ok_lookup(), min_daa_score=DAA)).verified


async def test_l1_daa_depth_confirmations() -> None:
    lookup = _ok_lookup()
    lookup.virtual = DAA + 99
    assert (await _verify(lookup, min_daa_depth=100)).failure_reason == "insufficient_confirmations"
    lookup.virtual = DAA + 100
    assert (await _verify(lookup, min_daa_depth=100)).verified
    lookup.virtual = DAA - 1
    assert (await _verify(lookup, min_daa_depth=1)).failure_reason == "daa_score_ahead_of_virtual"


@pytest.mark.parametrize("txid", ["A1" * 32, "a1" * 31, "0x" + "a1" * 31, "", None, 123, "g1" * 32, "a1" * 32 + "\n"])
async def test_l1_malformed_txid(txid: Any) -> None:
    lookup = _ok_lookup()
    proof = await _verify(lookup, buyer_kas_txid=txid)
    assert (proof.verified, proof.failure_reason, proof.buyer_kas_txid) == (False, "invalid_txid", "")
    assert lookup.calls == []


@pytest.mark.parametrize("amount", [0, -1, True, 1.0, "2000000000", None, MAX_SWAP_INPUT_SOMPI + 1])
async def test_l1_bad_expected_swap_amount(amount: Any) -> None:
    proof = await _verify(_ok_lookup(), expected_swap_input_sompi=amount)
    assert proof.failure_reason == "invalid_expected_swap_input_sompi"


@pytest.mark.parametrize("fee", [0, -5, True, 3.0, "30000000"])
async def test_l1_bad_expected_fee_amount(fee: Any) -> None:
    assert (await _verify(_ok_lookup(), expected_protocol_fee_sompi=fee)).failure_reason == (
        "invalid_expected_protocol_fee_sompi"
    )


@pytest.mark.parametrize(
    "outputs",
    [
        (KaspaTxOutput(0, True, DEP_TN, None), KaspaTxOutput(1, FEE, TRE_TN, None)),  # type: ignore[arg-type]
        (KaspaTxOutput(0, -1, DEP_TN, None), KaspaTxOutput(1, FEE, TRE_TN, None)),
        (KaspaTxOutput(0, SWAP, DEP_TN, None), KaspaTxOutput(0, FEE, TRE_TN, None)),  # duplicate index
        (KaspaTxOutput(-1, SWAP, DEP_TN, None), KaspaTxOutput(1, FEE, TRE_TN, None)),
        (KaspaTxOutput(0, 1 << 64, DEP_TN, None), KaspaTxOutput(1, FEE, TRE_TN, None)),
    ],
)
async def test_l1_malformed_outputs_fail_closed(outputs: tuple[KaspaTxOutput, ...]) -> None:
    lookup = FakeLookup({TXID_A: _record(outputs)})
    assert (await _verify(lookup)).failure_reason == "malformed_reply"


async def test_l1_no_outputs() -> None:
    assert (await _verify(FakeLookup({TXID_A: _record([])}))).failure_reason == "missing_outputs"


async def test_l1_output_script_disagreeing_with_address_fails_closed() -> None:
    # An indexer claiming the deposit address but carrying the treasury script (or vice versa) is inconsistent.
    lying = FakeLookup({TXID_A: _record([_out(0, DEP_TN, SWAP, script=_script(TRE_TN)), _out(1, TRE_TN, FEE)])})
    assert (await _verify(lying)).failure_reason == "inconsistent_output"
    hidden = FakeLookup({TXID_A: _record([_out(0, "", SWAP, script=_script(DEP_TN)), _out(1, TRE_TN, FEE)])})
    assert (await _verify(hidden)).failure_reason == "inconsistent_output"


async def test_l1_outputs_without_scripts_match_by_address() -> None:
    lookup = FakeLookup({TXID_A: _record([_out(0, DEP_TN, SWAP, script=False), _out(1, TRE_TN, FEE, script=False)])})
    assert (await _verify(lookup)).verified


async def test_l1_tx_not_found_and_txid_mismatch() -> None:
    assert (await _verify(FakeLookup())).failure_reason == "tx_not_found"
    swapped = FakeLookup({TXID_A: _record([(DEP_TN, SWAP), (TRE_TN, FEE)], txid=TXID_B)})
    assert (await _verify(swapped)).failure_reason == "txid_mismatch"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RpcUnavailableError("node down"), "lookup_unavailable"),
        (RuntimeError("boom"), "lookup_unavailable"),
        (SettlementVerificationError("malformed_reply", "bad"), "malformed_reply"),
    ],
)
async def test_l1_rpc_errors_fail_closed(error: BaseException, reason: str) -> None:
    proof = await _verify(FakeLookup(error=error))
    assert (proof.verified, proof.failure_reason) == (False, reason)


async def test_l1_lookup_timeout_fails_closed() -> None:
    lookup = FakeLookup({TXID_A: _record([(DEP_TN, SWAP), (TRE_TN, FEE)])}, delay=0.5)
    proof = await KaspaL1SettlementVerifier(lookup, timeout_s=0.05).verify(
        buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
    )
    assert proof.failure_reason == "lookup_timeout"


async def test_l1_non_record_reply_fails_closed() -> None:
    lookup = FakeLookup()
    lookup.records = {TXID_A: {"outputs": []}}  # type: ignore[dict-item]
    assert (await _verify(lookup)).failure_reason == "malformed_reply"


async def test_l1_functional_form_and_raise_for_failure() -> None:
    proof = await verify_atomic_l1_settlement(
        _ok_lookup(),
        buyer_kas_txid=TXID_A,
        swap_deposit_address=DEP_TN,
        treasury_address=TRE_TN,
        expected_swap_input_sompi=SWAP,
    )
    assert proof.verified
    bad = await verify_atomic_l1_settlement(
        _ok_lookup(),
        buyer_kas_txid=TXID_A,
        swap_deposit_address=DEP_TN,
        treasury_address=TRE_TN,
        expected_swap_input_sompi=SWAP,
        network="kaspa:testnet-11",
    )
    assert (bad.verified, bad.failure_reason) == (False, "unsupported_network")
    with pytest.raises(SettlementVerificationError) as info:
        bad.raise_for_failure()
    assert info.value.code == "unsupported_network"


def test_l1_constructor_validation() -> None:
    assert isinstance(FakeLookup(), KaspaTxLookup)
    with pytest.raises(SettlementVerificationError):
        KaspaL1SettlementVerifier(object())  # type: ignore[arg-type]
    with pytest.raises(SettlementVerificationError):
        KaspaL1SettlementVerifier(FakeLookup(), timeout_s=0)
    with pytest.raises(SettlementVerificationError):
        KaspaL1SettlementVerifier(FakeLookup(), network="testnet-11")


# ============================================================================================ L1 engine adapter


class _Settings:
    def __init__(self, network: str) -> None:
        self.kaspa_network = network


class FakeEngine:
    def __init__(self, utxos: dict[str, list[dict[str, Any]]], *, network: str = "kaspa:testnet-10") -> None:
        self._settings = _Settings(network)
        self.utxos = utxos
        self.virtual = DAA + 50

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return self.utxos.get(address, [])

    async def virtual_daa_score(self) -> int:
        return self.virtual


def _utxo(txid: str, index: int, address: str, amount: int, *, daa: Any = DAA) -> dict[str, Any]:
    return {
        "address": address,
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": "0000" + _script(address),
            "blockDaaScore": daa,
            "isCoinbase": False,
        },
    }


async def test_engine_adapter_requires_explicit_utxo_index_opt_in() -> None:
    engine = FakeEngine({DEP_TN: [_utxo(TXID_A, 0, DEP_TN, SWAP)], TRE_TN: [_utxo(TXID_A, 1, TRE_TN, FEE)]})
    lookup = KaspaEngineTxLookup(engine)
    default = await KaspaL1SettlementVerifier(lookup).verify(
        buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
    )
    assert default.failure_reason == "missing_accepting_block_hash"
    opted = await KaspaL1SettlementVerifier(lookup, allow_utxo_index_acceptance=True).verify(
        buyer_kas_txid=TXID_A,
        swap_deposit_address=DEP_TN,
        treasury_address=TRE_TN,
        expected_swap_input_sompi=SWAP,
        min_daa_depth=50,
    )
    assert opted.verified and opted.accepting_block_hash == "" and opted.daa_score == DAA


async def test_engine_adapter_split_tx_and_other_txids_ignored() -> None:
    engine = FakeEngine(
        {
            DEP_TN: [_utxo(TXID_A, 0, DEP_TN, SWAP), _utxo(TXID_B, 0, DEP_TN, SWAP)],
            TRE_TN: [_utxo(TXID_B, 1, TRE_TN, FEE)],
        }
    )
    verifier = KaspaL1SettlementVerifier(KaspaEngineTxLookup(engine), allow_utxo_index_acceptance=True)
    args = {"swap_deposit_address": DEP_TN, "treasury_address": TRE_TN, "expected_swap_input_sompi": SWAP}
    assert (await verifier.verify(buyer_kas_txid=TXID_A, **args)).failure_reason == "missing_fee_output"
    assert (await verifier.verify(buyer_kas_txid=TXID_B, **args)).verified
    assert (await verifier.verify(buyer_kas_txid="d4" * 32, **args)).failure_reason == "tx_not_found"


async def test_engine_adapter_network_mismatch() -> None:
    engine = FakeEngine({}, network="kaspa:mainnet")
    proof = await KaspaL1SettlementVerifier(KaspaEngineTxLookup(engine), allow_utxo_index_acceptance=True).verify(
        buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
    )
    assert proof.failure_reason == "network_mismatch"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e["utxoEntry"].__setitem__("amount", True),
        lambda e: e["utxoEntry"].__setitem__("amount", "5"),
        lambda e: e["utxoEntry"].__setitem__("scriptPublicKey", "zz"),
        lambda e: e["utxoEntry"].__setitem__("blockDaaScore", -1),
        lambda e: e["outpoint"].__setitem__("index", None),
        lambda e: e.pop("utxoEntry"),
    ],
)
async def test_engine_adapter_malformed_entries_fail_closed(mutate: Callable[[dict[str, Any]], Any]) -> None:
    bad = _utxo(TXID_A, 0, DEP_TN, SWAP)
    mutate(bad)
    engine = FakeEngine({DEP_TN: [bad], TRE_TN: [_utxo(TXID_A, 1, TRE_TN, FEE)]})
    proof = await KaspaL1SettlementVerifier(KaspaEngineTxLookup(engine), allow_utxo_index_acceptance=True).verify(
        buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
    )
    assert (proof.verified, proof.failure_reason) == (False, "malformed_reply")


async def test_engine_adapter_disagreeing_daa_scores_fail_closed() -> None:
    engine = FakeEngine(
        {DEP_TN: [_utxo(TXID_A, 0, DEP_TN, SWAP)], TRE_TN: [_utxo(TXID_A, 1, TRE_TN, FEE, daa=DAA + 1)]}
    )
    proof = await KaspaL1SettlementVerifier(KaspaEngineTxLookup(engine), allow_utxo_index_acceptance=True).verify(
        buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
    )
    assert proof.failure_reason == "malformed_reply"


# ============================================================================================ L1 REST adapter


def _rest_handler(
    *,
    network_name: str = "kaspa-testnet-10",
    tx_status: int = 200,
    tx_body: dict[str, Any] | None = None,
    block_daa: Any = str(DAA),
) -> Callable[[httpx.Request], httpx.Response]:
    body = tx_body or {
        "transaction_id": TXID_A,
        "is_accepted": True,
        "accepting_block_hash": BLOCK_HASH,
        "outputs": [
            {"index": 0, "amount": SWAP, "script_public_key": _script(DEP_TN), "script_public_key_address": DEP_TN},
            {"index": 1, "amount": FEE, "script_public_key": _script(TRE_TN), "script_public_key_address": TRE_TN},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/info/blockdag":
            return httpx.Response(200, json={"networkName": network_name, "virtualDaaScore": str(DAA + 10)})
        if path == f"/transactions/{TXID_A}":
            return httpx.Response(tx_status, json=body)
        if path == f"/blocks/{BLOCK_HASH}":
            return httpx.Response(200, json={"header": {"daaScore": block_daa}, "verboseData": {"hash": BLOCK_HASH}})
        return httpx.Response(404, json={})

    return handler


async def _rest_verify(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> L1SettlementProof:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://indexer.test") as client:
        lookup = RestKaspaTxLookup(base_url="https://indexer.test", client=client)
        return await KaspaL1SettlementVerifier(lookup).verify(
            buyer_kas_txid=TXID_A,
            swap_deposit_address=DEP_TN,
            treasury_address=TRE_TN,
            expected_swap_input_sompi=SWAP,
            **kw,
        )


async def test_rest_adapter_happy_path_with_depth() -> None:
    proof = await _rest_verify(_rest_handler(), min_daa_depth=10)
    assert proof.verified and proof.accepting_block_hash == BLOCK_HASH and proof.daa_score == DAA


async def test_rest_adapter_failures() -> None:
    assert (await _rest_verify(_rest_handler(network_name="kaspa-mainnet"))).failure_reason == "network_mismatch"
    assert (await _rest_verify(_rest_handler(tx_status=404))).failure_reason == "tx_not_found"
    assert (await _rest_verify(_rest_handler(tx_status=503))).failure_reason == "lookup_unavailable"
    assert (await _rest_verify(_rest_handler(block_daa="-1"))).failure_reason == "malformed_reply"
    unaccepted = {"transaction_id": TXID_A, "is_accepted": False, "accepting_block_hash": None, "outputs": []}
    assert (await _rest_verify(_rest_handler(tx_body=unaccepted))).failure_reason == "tx_not_accepted"
    other = {"transaction_id": TXID_B, "is_accepted": True, "accepting_block_hash": BLOCK_HASH, "outputs": []}
    assert (await _rest_verify(_rest_handler(tx_body=other))).failure_reason == "txid_mismatch"
    lying = {
        "transaction_id": TXID_A,
        "is_accepted": True,
        "accepting_block_hash": BLOCK_HASH,
        "outputs": [
            {"index": 0, "amount": SWAP, "script_public_key": _script(CHANGE_TN), "script_public_key_address": DEP_TN},
            {"index": 1, "amount": FEE, "script_public_key": _script(TRE_TN), "script_public_key_address": TRE_TN},
        ],
    }
    assert (await _rest_verify(_rest_handler(tx_body=lying))).failure_reason == "inconsistent_output"


async def test_rest_adapter_transport_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    assert (await _rest_verify(boom)).failure_reason == "lookup_unavailable"


# ============================================================================================ EVM / Base USDC

MERCHANT_EVM = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"  # EIP-55 reference vector
OTHER_EVM = "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359"
FAKE_TOKEN = "0x1111111111111111111111111111111111111111"
TX_EVM = "0x" + "ab" * 32
BLOCK_EVM = 1_000


def _topic_addr(address: str, *, pad: str = "0" * 24) -> str:
    return "0x" + pad + address[2:].lower()


def _transfer_log(
    *,
    to: str = MERCHANT_EVM,
    value: int = 5_000_000,
    token: str = BASE_USDC_CONTRACT,
    removed: bool = False,
    pad: str = "0" * 24,
) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _topic_addr(OTHER_EVM), _topic_addr(to, pad=pad)],
        "data": "0x" + format(value, "064x"),
        "removed": removed,
    }


def _receipt(logs: list[dict[str, Any]], *, status: str = "0x1", tx: str = TX_EVM, block: int = BLOCK_EVM) -> Any:
    return {"transactionHash": tx, "status": status, "blockNumber": hex(block), "logs": logs}


class FakeRpc:
    def __init__(self, receipt: Any, head: Any = hex(BLOCK_EVM + 11), error: BaseException | None = None) -> None:
        self.receipt = receipt
        self.head = head
        self.error = error
        self.calls: list[str] = []

    async def call(self, method: str, params: list[Any]) -> Any:
        self.calls.append(method)
        if self.error is not None:
            raise self.error
        if method == "eth_getTransactionReceipt":
            return self.receipt
        if method == "eth_blockNumber":
            return self.head
        raise AssertionError(method)


async def _evm(rpc: Any, **kw: Any) -> DestinationArrivalProof:
    args: dict[str, Any] = {
        "tx_hash": TX_EVM,
        "merchant_destination_address": MERCHANT_EVM,
        "expected_amount_atomic": 5_000_000,
        "min_confirmations": 12,
    }
    args.update(kw)
    return await BaseUsdcVerifier(rpc).verify_arrival(**args)


async def test_base_happy_exact() -> None:
    proof = await _evm(FakeRpc(_receipt([_transfer_log()])))
    assert proof == DestinationArrivalProof(
        rail="base_usdc",
        tx_hash=TX_EVM,
        token_contract=BASE_USDC_CONTRACT,
        recipient=MERCHANT_EVM,
        amount_atomic=5_000_000,
        block_number=BLOCK_EVM,
        confirmations=12,
        verified=True,
    )


async def test_base_happy_overpaid_multi_transfer_and_recipient_case() -> None:
    logs = [_transfer_log(value=2_000_000), _transfer_log(value=3_000_001), _transfer_log(to=OTHER_EVM, value=9)]
    for recipient in (MERCHANT_EVM, MERCHANT_EVM.lower(), "0x" + MERCHANT_EVM[2:].upper()):
        proof = await _evm(FakeRpc(_receipt(logs)), merchant_destination_address=recipient)
        assert proof.verified and proof.amount_atomic == 5_000_001 and proof.recipient == MERCHANT_EVM


async def test_base_tx_hash_uppercase_normalized() -> None:
    proof = await _evm(FakeRpc(_receipt([_transfer_log()])), tx_hash="0x" + "AB" * 32)
    assert proof.verified and proof.tx_hash == TX_EVM


@pytest.mark.parametrize(
    ("receipt", "reason"),
    [
        (_receipt([_transfer_log()], status="0x0"), "tx_reverted"),
        ({**_receipt([_transfer_log()]), "status": None}, "malformed_status"),
        ({k: v for k, v in _receipt([_transfer_log()]).items() if k != "status"}, "malformed_status"),
        (_receipt([_transfer_log()], status="0x01"), "malformed_status"),
        (None, "tx_not_found"),
        ([], "malformed_reply"),
        (_receipt([_transfer_log()], tx="0x" + "cd" * 32), "tx_hash_mismatch"),
        (_receipt([_transfer_log(token=FAKE_TOKEN)]), "no_matching_transfer"),
        (_receipt([_transfer_log(removed=True)]), "no_matching_transfer"),
        (_receipt([_transfer_log(to=OTHER_EVM)]), "no_matching_transfer"),
        (_receipt([_transfer_log(pad="0" * 23 + "1")]), "no_matching_transfer"),
        (_receipt([_transfer_log(value=4_999_999)]), "underpaid"),
        (_receipt([]), "no_matching_transfer"),
        ({**_receipt([]), "logs": None}, "malformed_reply"),
        ({**_receipt([_transfer_log()]), "blockNumber": "0x"}, "malformed_reply"),
        ({**_receipt([_transfer_log()]), "blockNumber": "1000"}, "malformed_reply"),
        ({**_receipt([_transfer_log()]), "blockNumber": "0x03e8"}, "malformed_reply"),
        (_receipt([{**_transfer_log(), "data": "0x1234"}]), "malformed_reply"),
        (_receipt([{**_transfer_log(), "data": "0x" + "g" * 64}]), "malformed_reply"),
        (_receipt([{**_transfer_log(), "removed": "yes"}]), "malformed_reply"),
        (
            _receipt([{**_transfer_log(), "topics": [*_transfer_log()["topics"], "0x" + "00" * 32]}]),
            "no_matching_transfer",
        ),
    ],
)
async def test_base_red_team_receipts(receipt: Any, reason: str) -> None:
    proof = await _evm(FakeRpc(receipt))
    assert (proof.verified, proof.failure_reason) == (False, reason)


async def test_base_spoofed_log_does_not_add_to_real_transfer() -> None:
    logs = [_transfer_log(value=1_000_000), _transfer_log(token=FAKE_TOKEN, value=10**12)]
    proof = await _evm(FakeRpc(_receipt(logs)))
    assert (proof.failure_reason, proof.amount_atomic) == ("underpaid", 1_000_000)


async def test_base_confirmations() -> None:
    assert (await _evm(FakeRpc(_receipt([_transfer_log()]), head=hex(BLOCK_EVM + 10)))).failure_reason == (
        "insufficient_confirmations"
    )
    assert (await _evm(FakeRpc(_receipt([_transfer_log()]), head=hex(BLOCK_EVM - 1)))).failure_reason == (
        "block_ahead_of_head"
    )
    assert (await _evm(FakeRpc(_receipt([_transfer_log()]), head=hex(BLOCK_EVM)), min_confirmations=1)).verified
    assert (await _evm(FakeRpc(_receipt([_transfer_log()]), head=7))).failure_reason == "malformed_reply"


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"tx_hash": "ab" * 32}, "invalid_tx_hash"),
        ({"tx_hash": "0x" + "ab" * 31}, "invalid_tx_hash"),
        ({"tx_hash": None}, "invalid_tx_hash"),
        (
            {"merchant_destination_address": "0x5AAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"},
            "invalid_merchant_destination_address",
        ),
        ({"merchant_destination_address": "0x" + "00" * 20}, "invalid_merchant_destination_address"),
        ({"merchant_destination_address": TRON_USDT_CONTRACT}, "invalid_merchant_destination_address"),
        ({"expected_amount_atomic": 0}, "invalid_expected_amount_atomic"),
        ({"expected_amount_atomic": True}, "invalid_expected_amount_atomic"),
        ({"expected_amount_atomic": 5.0}, "invalid_expected_amount_atomic"),
        ({"min_confirmations": 0}, "invalid_min_confirmations"),
        ({"min_confirmations": True}, "invalid_min_confirmations"),
    ],
)
async def test_base_invalid_inputs(kw: dict[str, Any], reason: str) -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]))
    proof = await _evm(rpc, **kw)
    assert (proof.verified, proof.failure_reason) == (False, reason)
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SettlementVerificationError("rpc_error", "x"), "rpc_error"),
        (RuntimeError("boom"), "rpc_unavailable"),
        (TimeoutError(), "rpc_timeout"),
    ],
)
async def test_base_rpc_errors_fail_closed(error: BaseException, reason: str) -> None:
    assert (await _evm(FakeRpc(None, error=error))).failure_reason == reason


async def test_base_rpc_slow_transport_times_out() -> None:
    class Slow:
        async def call(self, method: str, params: list[Any]) -> Any:
            await asyncio.sleep(1)

    proof = await BaseUsdcVerifier(Slow(), timeout_s=0.05).verify_arrival(
        tx_hash=TX_EVM, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=1
    )
    assert proof.failure_reason == "rpc_timeout"


def _jsonrpc_handler(responder: Callable[[dict[str, Any]], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: responder(json.loads(request.content)))


async def _evm_http(responder: Callable[[dict[str, Any]], httpx.Response]) -> DestinationArrivalProof:
    async with httpx.AsyncClient(transport=_jsonrpc_handler(responder)) as client:
        verifier = BaseUsdcVerifier(HttpxJsonRpcTransport("https://base.test/rpc", client=client))
        return await verifier.verify_arrival(
            tx_hash=TX_EVM, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=5_000_000
        )


def _good_reply(request: dict[str, Any]) -> httpx.Response:
    result = _receipt([_transfer_log()]) if request["method"] == "eth_getTransactionReceipt" else hex(BLOCK_EVM + 20)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request["id"], "result": result})


async def test_base_httpx_transport_happy() -> None:
    proof = await _evm_http(_good_reply)
    assert proof.verified and proof.confirmations == 21


@pytest.mark.parametrize(
    ("responder", "reason"),
    [
        (lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": r["id"] + 1, "result": None}), "malformed_reply"),
        (lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": r["id"], "error": {"code": -1}}), "rpc_error"),
        (lambda r: httpx.Response(200, json={"jsonrpc": "1.0", "id": r["id"], "result": None}), "malformed_reply"),
        (lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": r["id"]}), "malformed_reply"),
        (lambda r: httpx.Response(200, json=[1, 2]), "malformed_reply"),
        (lambda r: httpx.Response(200, content=b"not json"), "malformed_reply"),
        (lambda r: httpx.Response(503, json={}), "rpc_unavailable"),
    ],
)
async def test_base_httpx_transport_failures(
    responder: Callable[[dict[str, Any]], httpx.Response], reason: str
) -> None:
    assert (await _evm_http(responder)).failure_reason == reason


def test_base_verifier_constructor() -> None:
    verifier = BaseUsdcVerifier(FakeRpc(None))
    assert verifier.token_contract == BASE_USDC_CONTRACT and verifier.rail == "base_usdc"
    assert isinstance(verifier, DestinationVerifier)
    with pytest.raises(SettlementVerificationError):
        BaseUsdcVerifier(object())  # type: ignore[arg-type]
    with pytest.raises(SettlementVerificationError):
        BaseUsdcVerifier(FakeRpc(None), token_contract="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02914")
    with pytest.raises(SettlementVerificationError):
        HttpxJsonRpcTransport("ftp://base.test")


# ============================================================================================ 6-decimal arithmetic


@pytest.mark.parametrize(
    ("amount", "atomic"),
    [
        ("0.000001", 1),
        (Decimal("0.000001"), 1),
        ("1.234567", 1_234_567),
        ("1", 1_000_000),
        (5, 5_000_000),
        ("1000000.000000", 1_000_000_000_000),
        ("1.2345670000", 1_234_567),
        ("1e-6", 1),
    ],
)
def test_usdc_decimal_to_atomic_exact(amount: Any, atomic: int) -> None:
    assert usdc_decimal_to_atomic(amount) == atomic


def test_usdc_decimal_sub_atomic_precision() -> None:
    with pytest.raises(SettlementVerificationError) as info:
        usdc_decimal_to_atomic("1.2345671")
    assert info.value.code == "sub_atomic_precision"
    assert usdc_decimal_to_atomic("1.2345671", rounding="up") == 1_234_568
    assert usdc_decimal_to_atomic("1.2345679", rounding="down") == 1_234_567
    assert usdc_decimal_to_atomic("0.0000001", rounding="up") == 1
    with pytest.raises(SettlementVerificationError):
        usdc_decimal_to_atomic("0.0000001", rounding="down")  # rounds to zero
    with pytest.raises(SettlementVerificationError):
        usdc_decimal_to_atomic("0.0000001")


@pytest.mark.parametrize(
    "bad", [1.5, 0.1, True, "0", "-1", Decimal("-0.000001"), "NaN", "Infinity", "abc", "", " 1", "1e400", None, 0]
)
def test_usdc_decimal_rejects_bad_amounts(bad: Any) -> None:
    with pytest.raises(SettlementVerificationError):
        usdc_decimal_to_atomic(bad)


def test_usdc_decimal_rejects_bad_rounding_and_round_trips() -> None:
    with pytest.raises(SettlementVerificationError):
        usdc_decimal_to_atomic("1", rounding="nearest")  # type: ignore[arg-type]
    assert atomic_to_usdc_decimal(1_234_567) == Decimal("1.234567")
    assert usdc_decimal_to_atomic(atomic_to_usdc_decimal(1)) == 1


# ============================================================================================ Tron TRC20 USDT

USDT_HEX = "a614f803b6fd780986a42c78ec9c7f77e6ded13c"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _tron_address(body_hex: str) -> str:
    payload = bytes([0x41]) + bytes.fromhex(body_hex)
    raw = payload + hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


MERCHANT_TRON_HEX = "7e5f4552091a69125d5dfcb7b8c2659029395bdf"
MERCHANT_TRON = _tron_address(MERCHANT_TRON_HEX)
OTHER_TRON_HEX = "2b5ad5c4795c026514f8317c7a215e218dccd6cf"
FAKE_TRON_TOKEN_HEX = "1234567890abcdef1234567890abcdef12345678"
TX_TRON = "ef" * 32
TRON_BLOCK = 60_000_000


def _tron_log(
    *,
    to_hex: str = MERCHANT_TRON_HEX,
    value: int = 7_500_000,
    token_hex: str = USDT_HEX,
    pad: str = "0" * 24,
    prefix: str = "",
) -> dict[str, Any]:
    return {
        "address": token_hex,
        "topics": [
            prefix + ERC20_TRANSFER_TOPIC0[2:],
            prefix + "0" * 24 + OTHER_TRON_HEX,
            prefix + pad + to_hex,
        ],
        "data": prefix + format(value, "064x"),
    }


def _tron_info(logs: list[dict[str, Any]] | None, *, result: Any = "SUCCESS", **extra: Any) -> dict[str, Any]:
    info: dict[str, Any] = {
        "id": TX_TRON,
        "blockNumber": TRON_BLOCK,
        "contract_address": "41" + USDT_HEX,
        "receipt": {"result": result, "energy_usage_total": 13_000},
    }
    if result is None:
        info["receipt"] = {"energy_usage_total": 1}
    if logs is not None:
        info["log"] = logs
    info.update(extra)
    return info


class FakeTron:
    def __init__(self, info: Any, now: Any = None, error: BaseException | None = None) -> None:
        self.info = info
        self.now = now if now is not None else {"block_header": {"raw_data": {"number": TRON_BLOCK + 19}}}
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append((path, body))
        if self.error is not None:
            raise self.error
        if path.endswith("gettransactioninfobyid"):
            return self.info
        if path.endswith("getnowblock"):
            return self.now
        raise AssertionError(path)


async def _tron(transport: Any, **kw: Any) -> DestinationArrivalProof:
    args: dict[str, Any] = {
        "tx_hash": TX_TRON,
        "merchant_destination_address": MERCHANT_TRON,
        "expected_amount_atomic": 7_500_000,
        "min_confirmations": 20,
    }
    args.update(kw)
    return await TronUsdtVerifier(transport).verify_arrival(**args)


def test_tron_usdt_contract_decodes_to_expected_hex() -> None:
    assert tron_address_hex(TRON_USDT_CONTRACT, "token_contract") == USDT_HEX
    assert TronUsdtVerifier(FakeTron({})).token_contract_hex == USDT_HEX
    assert _tron_address(USDT_HEX) == TRON_USDT_CONTRACT
    assert tron_log_address_hex("41" + USDT_HEX.upper()) == USDT_HEX
    assert tron_log_address_hex("0x" + USDT_HEX) == USDT_HEX
    assert tron_log_address_hex("42" + USDT_HEX) is None


async def test_tron_happy_20_byte_log_address() -> None:
    transport = FakeTron(_tron_info([_tron_log()]))
    proof = await _tron(transport)
    assert proof == DestinationArrivalProof(
        rail="tron_trc20_usdt",
        tx_hash=TX_TRON,
        token_contract=TRON_USDT_CONTRACT,
        recipient=MERCHANT_TRON,
        amount_atomic=7_500_000,
        block_number=TRON_BLOCK,
        confirmations=20,
        verified=True,
    )
    assert transport.calls[0] == ("/walletsolidity/gettransactioninfobyid", {"value": TX_TRON})
    assert transport.calls[1][0] == "/walletsolidity/getnowblock"


async def test_tron_happy_41_prefixed_log_address_0x_words_overpaid_multi() -> None:
    logs = [
        {**_tron_log(value=5_000_000), "address": "41" + USDT_HEX},
        _tron_log(value=2_600_000, prefix="0x"),
        _tron_log(to_hex=OTHER_TRON_HEX, value=10**9),
    ]
    proof = await _tron(FakeTron(_tron_info(logs)), tx_hash=TX_TRON.upper())
    assert proof.verified and proof.amount_atomic == 7_600_000 and proof.tx_hash == TX_TRON


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        ({}, "tx_not_found"),
        ([], "malformed_reply"),
        (None, "malformed_reply"),
        (_tron_info([_tron_log()], result="REVERT"), "tx_failed"),
        (_tron_info([_tron_log()], result="OUT_OF_ENERGY"), "tx_failed"),
        (_tron_info([_tron_log()], result=None), "missing_receipt_result"),
        ({**_tron_info([_tron_log()]), "receipt": "SUCCESS"}, "missing_receipt_result"),
        ({**_tron_info([_tron_log()]), "result": "FAILED"}, "tx_failed"),
        (_tron_info([_tron_log()], id="00" * 32), "tx_hash_mismatch"),
        (_tron_info([_tron_log(token_hex=FAKE_TRON_TOKEN_HEX)]), "no_matching_transfer"),
        (_tron_info([_tron_log(to_hex=OTHER_TRON_HEX)]), "no_matching_transfer"),
        (_tron_info([_tron_log(pad="f" * 24)]), "no_matching_transfer"),
        (_tron_info([_tron_log(value=7_499_999)]), "underpaid"),
        (_tron_info(None), "no_matching_transfer"),
        (_tron_info([{**_tron_log(), "data": "12"}]), "malformed_reply"),
        (_tron_info([{**_tron_log(), "topics": "x"}]), "malformed_reply"),
        (_tron_info([_tron_log()], blockNumber=True), "malformed_reply"),
        (_tron_info([_tron_log()], blockNumber=-1), "malformed_reply"),
        (_tron_info([_tron_log()], blockNumber="60000000"), "malformed_reply"),
    ],
)
async def test_tron_red_team(info: Any, reason: str) -> None:
    proof = await _tron(FakeTron(info))
    assert (proof.verified, proof.failure_reason) == (False, reason)


async def test_tron_spoofed_token_does_not_add_to_real_transfer() -> None:
    logs = [_tron_log(value=1), _tron_log(token_hex=FAKE_TRON_TOKEN_HEX, value=10**15)]
    proof = await _tron(FakeTron(_tron_info(logs)))
    assert (proof.failure_reason, proof.amount_atomic) == ("underpaid", 1)


async def test_tron_confirmations() -> None:
    few = {"block_header": {"raw_data": {"number": TRON_BLOCK + 18}}}
    assert (await _tron(FakeTron(_tron_info([_tron_log()]), now=few))).failure_reason == "insufficient_confirmations"
    behind = {"block_header": {"raw_data": {"number": TRON_BLOCK - 1}}}
    assert (await _tron(FakeTron(_tron_info([_tron_log()]), now=behind))).failure_reason == "block_ahead_of_head"
    broken = {"block_header": {}}
    assert (await _tron(FakeTron(_tron_info([_tron_log()]), now=broken))).failure_reason == "malformed_reply"


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"tx_hash": "0x" + TX_TRON}, "invalid_tx_hash"),
        ({"tx_hash": TX_TRON[:-2]}, "invalid_tx_hash"),
        (
            {"merchant_destination_address": MERCHANT_TRON[:-1] + ("1" if MERCHANT_TRON[-1] != "1" else "2")},
            "invalid_merchant_destination_address",
        ),
        ({"merchant_destination_address": MERCHANT_EVM}, "invalid_merchant_destination_address"),
        ({"merchant_destination_address": "T" + "0" * 33}, "invalid_merchant_destination_address"),
        ({"merchant_destination_address": _tron_address("00" * 20)}, "invalid_merchant_destination_address"),
        ({"expected_amount_atomic": 0}, "invalid_expected_amount_atomic"),
        ({"expected_amount_atomic": False}, "invalid_expected_amount_atomic"),
        ({"min_confirmations": 0}, "invalid_min_confirmations"),
    ],
)
async def test_tron_invalid_inputs(kw: dict[str, Any], reason: str) -> None:
    transport = FakeTron(_tron_info([_tron_log()]))
    proof = await _tron(transport, **kw)
    assert (proof.verified, proof.failure_reason) == (False, reason)
    assert transport.calls == []


async def test_tron_transport_errors() -> None:
    assert (await _tron(FakeTron({}, error=RuntimeError("x")))).failure_reason == "rpc_unavailable"
    assert (await _tron(FakeTron({}, error=TimeoutError()))).failure_reason == "rpc_timeout"


async def test_tron_httpx_transport() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("gettransactioninfobyid"):
            return httpx.Response(200, json=_tron_info([_tron_log()]))
        return httpx.Response(200, json={"block_header": {"raw_data": {"number": TRON_BLOCK + 30}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxTronTransport("https://tron.test", client=client, api_key="k")
        proof = await TronUsdtVerifier(transport).verify_arrival(
            tx_hash=TX_TRON, merchant_destination_address=MERCHANT_TRON, expected_amount_atomic=7_500_000
        )
    assert proof.verified and proof.confirmations == 31
    assert seen[0].headers["TRON-PRO-API-KEY"] == "k"
    assert json.loads(seen[0].content) == {"value": TX_TRON}

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        failed = await TronUsdtVerifier(HttpxTronTransport("https://tron.test", client=client)).verify_arrival(
            tx_hash=TX_TRON, merchant_destination_address=MERCHANT_TRON, expected_amount_atomic=1
        )
    assert failed.failure_reason == "rpc_unavailable"


def test_tron_verifier_constructor() -> None:
    assert isinstance(TronUsdtVerifier(FakeTron({})), DestinationVerifier)
    with pytest.raises(SettlementVerificationError):
        TronUsdtVerifier(object())  # type: ignore[arg-type]
    with pytest.raises(SettlementVerificationError):
        TronUsdtVerifier(FakeTron({}), token_contract="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6u")


# ============================================================================================ mock verifier

MOCK_TX = "0x" + "9a" * 32


def _mock() -> MockDestinationVerifier:
    verifier = MockDestinationVerifier()
    verifier.register_arrival(tx_hash=MOCK_TX, recipient=MERCHANT_EVM, amount_atomic=1_000_000, confirmations=12)
    verifier.register_arrival(tx_hash="9b" * 32, recipient=MERCHANT_TRON, amount_atomic=5, confirmations=3)
    verifier.register_arrival(tx_hash="9c" * 32, recipient=MERCHANT_EVM, amount_atomic=5, succeeded=False)
    return verifier


async def test_mock_deterministic_pass_and_case_insensitive_evm() -> None:
    verifier = _mock()
    assert isinstance(verifier, DestinationVerifier)
    first = await verifier.verify_arrival(
        tx_hash=MOCK_TX.upper().replace("0X", "0x"),
        merchant_destination_address=MERCHANT_EVM.lower(),
        expected_amount_atomic=1_000_000,
    )
    second = await verifier.verify_arrival(
        tx_hash=MOCK_TX, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=1_000_000
    )
    assert first == second and first.verified and first.rail == "mock"


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"merchant_destination_address": OTHER_EVM}, "no_matching_transfer"),
        ({"expected_amount_atomic": 1_000_001}, "underpaid"),
        ({"min_confirmations": 13}, "insufficient_confirmations"),
        ({"tx_hash": "0x" + "00" * 32}, "tx_not_found"),
        ({"tx_hash": "9c" * 32}, "tx_failed"),
        ({"tx_hash": "nope"}, "invalid_tx_hash"),
        ({"expected_amount_atomic": 0}, "invalid_expected_amount_atomic"),
        ({"min_confirmations": 0}, "invalid_min_confirmations"),
    ],
)
async def test_mock_failures(kw: dict[str, Any], reason: str) -> None:
    args: dict[str, Any] = {
        "tx_hash": MOCK_TX,
        "merchant_destination_address": MERCHANT_EVM,
        "expected_amount_atomic": 1_000_000,
        "min_confirmations": 12,
    }
    args.update(kw)
    proof = await _mock().verify_arrival(**args)
    assert (proof.verified, proof.failure_reason) == (False, reason)


async def test_mock_tron_recipient_is_case_sensitive() -> None:
    proof = await _mock().verify_arrival(
        tx_hash="9b" * 32,
        merchant_destination_address=MERCHANT_TRON.lower(),
        expected_amount_atomic=5,
        min_confirmations=1,
    )
    assert proof.failure_reason == "no_matching_transfer"


def test_mock_duplicate_registration_refused() -> None:
    verifier = _mock()
    verifier.register_arrival(tx_hash=MOCK_TX, recipient=MERCHANT_EVM, amount_atomic=1_000_000, confirmations=12)
    with pytest.raises(SettlementVerificationError):
        verifier.register_arrival(tx_hash=MOCK_TX, recipient=MERCHANT_EVM, amount_atomic=2, confirmations=12)
