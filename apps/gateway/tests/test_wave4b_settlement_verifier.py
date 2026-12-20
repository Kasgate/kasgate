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
    BASE_CHAIN_ID,
    BASE_USDC_CONTRACT,
    DEFAULT_MIN_DAA_DEPTH,
    ERC20_TRANSFER_TOPIC0,
    FEE_FLOOR_SOMPI,
    FORBIDDEN_RAILS,
    FORBIDDEN_TOKEN_CONTRACTS,
    MAX_RESPONSE_BYTES,
    MAX_SWAP_INPUT_SOMPI,
    TRON_MAINNET_GENESIS_BLOCK_ID,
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
    validate_endpoint_url,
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


async def test_l1_explicit_fee_below_legacy_protocol_minimum_is_checked_as_quoted() -> None:
    # Fee schedule v2: a quoted fee below the legacy 1.5 % minimum is accepted as-is.
    assert (await _verify(_ok_lookup(), expected_protocol_fee_sompi=FEE - 1)).verified
    # ... but the treasury output must still reach the quoted fee.
    proof = await _verify(_ok_lookup((DEP_TN, SWAP), (TRE_TN, FEE - 2)), expected_protocol_fee_sompi=FEE - 1)
    assert proof.failure_reason == "underpaid_fee_output"


# ============================================================================================ fee schedule v2 quotes


async def test_l1_zero_fee_single_output_settlement_passes() -> None:
    proof = await _verify(_ok_lookup((DEP_TN, SWAP)), expected_protocol_fee_sompi=0)
    assert proof.verified and proof.failure_reason is None
    assert (proof.swap_output_sompi, proof.fee_output_sompi) == (SWAP, 0)
    # The swap deposit must still be paid in full.
    proof = await _verify(_ok_lookup((DEP_TN, SWAP - 1)), expected_protocol_fee_sompi=0)
    assert proof.failure_reason == "underpaid_swap_output"
    # Without a quoted fee the legacy default still requires the treasury output.
    assert (await _verify(_ok_lookup((DEP_TN, SWAP)))).failure_reason == "missing_fee_output"


async def test_l1_hundred_kas_swap_at_075_percent_passes() -> None:
    swap, fee = 10_000_000_000, 75_000_000  # 100 KAS at 0.75 %
    proof = await _verify(
        _ok_lookup((DEP_TN, swap), (TRE_TN, fee)), expected_swap_input_sompi=swap, expected_protocol_fee_sompi=fee
    )
    assert proof.verified and proof.failure_reason is None
    assert (proof.swap_output_sompi, proof.fee_output_sompi) == (swap, fee)


async def test_l1_mismatched_quoted_fee_still_fails() -> None:
    swap, fee = 10_000_000_000, 75_000_000
    under = await _verify(
        _ok_lookup((DEP_TN, swap), (TRE_TN, fee - 1)), expected_swap_input_sompi=swap, expected_protocol_fee_sompi=fee
    )
    assert not under.verified and under.failure_reason == "underpaid_fee_output"
    missing = await _verify(_ok_lookup((DEP_TN, swap)), expected_swap_input_sompi=swap, expected_protocol_fee_sompi=fee)
    assert not missing.verified and missing.failure_reason == "missing_fee_output"
    # A zero quote does not excuse an underpaid swap deposit either.
    zero = await _verify(_ok_lookup((DEP_TN, swap - 1)), expected_swap_input_sompi=swap, expected_protocol_fee_sompi=0)
    assert not zero.verified and zero.failure_reason == "underpaid_swap_output"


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


@pytest.mark.parametrize("fee", [-1, -5, True, 3.0, "30000000"])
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
    sender: str = OTHER_EVM,
    sender_pad: str = "0" * 24,
) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _topic_addr(sender, pad=sender_pad), _topic_addr(to, pad=pad)],
        "data": "0x" + format(value, "064x"),
        "removed": removed,
    }


def _receipt(logs: list[dict[str, Any]], *, status: str = "0x1", tx: str = TX_EVM, block: int = BLOCK_EVM) -> Any:
    return {"transactionHash": tx, "status": status, "blockNumber": hex(block), "logs": logs}


class FakeRpc:
    def __init__(
        self,
        receipt: Any,
        head: Any = hex(BLOCK_EVM + 11),
        error: BaseException | None = None,
        chain_id: Any = "0x2105",
    ) -> None:
        self.receipt = receipt
        self.head = head
        self.chain_id = chain_id
        self.error = error
        self.calls: list[str] = []

    async def call(self, method: str, params: list[Any]) -> Any:
        self.calls.append(method)
        if self.error is not None:
            raise self.error
        if method == "eth_chainId":
            return self.chain_id.pop(0) if isinstance(self.chain_id, list) else self.chain_id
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
    results = {
        "eth_chainId": "0x2105",
        "eth_getTransactionReceipt": _receipt([_transfer_log()]),
        "eth_blockNumber": hex(BLOCK_EVM + 20),
    }
    result = results[request["method"]]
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
    "bad",
    [
        1.5,
        0.1,
        True,
        "0",
        "-1",
        Decimal("-0.000001"),
        "NaN",
        "Infinity",
        "abc",
        "",
        " 1",
        "1e400",
        None,
        0,
        "1_0",
        "١٢٣",
        "1e3",
        "1e-6",
        "+1",
        "-1",
        "1 ",
        "1.",
        ".5",
        "1\\n",
        "１２",
        "0x10",
    ],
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
    sender_hex: str = OTHER_TRON_HEX,
    sender_pad: str = "0" * 24,
) -> dict[str, Any]:
    return {
        "address": token_hex,
        "topics": [
            prefix + ERC20_TRANSFER_TOPIC0[2:],
            prefix + sender_pad + sender_hex,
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
    def __init__(self, info: Any, now: Any = None, error: BaseException | None = None, genesis: Any = None) -> None:
        self.info = info
        self.genesis = genesis if genesis is not None else {"blockID": TRON_MAINNET_GENESIS_BLOCK_ID}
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
        if path.endswith("getblockbynum"):
            return self.genesis.pop(0) if isinstance(self.genesis, list) else self.genesis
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


# ====================================================================================== Round 1 QA fixes (PR #108)
# ---- M1: Base eth_chainId


@pytest.mark.parametrize("chain_id", ["0x1", "0x14a34", "0x2104", "0x2106", "0x0"])
async def test_base_chain_id_mismatch_rejected_before_receipt(chain_id: str) -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]), chain_id=chain_id)
    proof = await _evm(rpc)
    assert (proof.verified, proof.failure_reason) == (False, "chain_id_mismatch")
    assert rpc.calls == ["eth_chainId"]


@pytest.mark.parametrize("chain_id", [None, 8453, "8453", "0x", "0x02105", "0xZZ", {"id": "0x2105"}, True, ""])
async def test_base_chain_id_malformed_rejected(chain_id: Any) -> None:
    proof = await _evm(FakeRpc(_receipt([_transfer_log()]), chain_id=chain_id))
    assert (proof.verified, proof.failure_reason) == (False, "chain_id_mismatch")


async def test_base_chain_id_checked_once_and_cached_on_success() -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]))
    verifier = BaseUsdcVerifier(rpc)
    args: dict[str, Any] = {
        "tx_hash": TX_EVM,
        "merchant_destination_address": MERCHANT_EVM,
        "expected_amount_atomic": 5_000_000,
        "min_confirmations": 12,
    }
    assert (await verifier.verify_arrival(**args)).verified
    assert (await verifier.verify_arrival(**args)).verified
    assert rpc.calls.count("eth_chainId") == 1 and rpc.calls.count("eth_getTransactionReceipt") == 2


async def test_base_chain_id_failure_is_never_cached() -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]), chain_id=["0x1", "0x2105", "0x2105"])
    verifier = BaseUsdcVerifier(rpc)
    args: dict[str, Any] = {
        "tx_hash": TX_EVM,
        "merchant_destination_address": MERCHANT_EVM,
        "expected_amount_atomic": 1,
    }
    assert (await verifier.verify_arrival(**args)).failure_reason == "chain_id_mismatch"
    assert (await verifier.verify_arrival(**args)).verified  # re-verified, now matches
    assert (await verifier.verify_arrival(**args)).verified  # and cached from here on
    assert rpc.calls.count("eth_chainId") == 2


async def test_base_chain_id_transport_error_not_cached_and_reported() -> None:
    class Flaky(FakeRpc):
        async def call(self, method: str, params: list[Any]) -> Any:
            if method == "eth_chainId" and not self.calls:
                self.calls.append(method)
                raise RuntimeError("down https://rpc.test/v2/SECRET")
            return await super().call(method, params)

    verifier = BaseUsdcVerifier(Flaky(_receipt([_transfer_log()])))
    args: dict[str, Any] = {
        "tx_hash": TX_EVM,
        "merchant_destination_address": MERCHANT_EVM,
        "expected_amount_atomic": 1,
    }
    first = await verifier.verify_arrival(**args)
    assert (first.verified, first.failure_reason) == (False, "rpc_unavailable")
    assert (await verifier.verify_arrival(**args)).verified


async def test_base_custom_expected_chain_id_base_sepolia() -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]), chain_id="0x14a34")
    proof = await BaseUsdcVerifier(rpc, expected_chain_id=84532).verify_arrival(
        tx_hash=TX_EVM, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=1
    )
    assert proof.verified
    assert BASE_CHAIN_ID == 8453 == 0x2105 and BaseUsdcVerifier(FakeRpc(None)).expected_chain_id == 8453


@pytest.mark.parametrize("bad", [0, -1, True, "8453", 8453.0, None, 1 << 300])
def test_base_expected_chain_id_validated(bad: Any) -> None:
    with pytest.raises(SettlementVerificationError):
        BaseUsdcVerifier(FakeRpc(None), expected_chain_id=bad)


# ---- L1: default DAA depth


def test_l1_default_min_daa_depth_is_ten() -> None:
    import inspect

    assert DEFAULT_MIN_DAA_DEPTH == 10
    assert inspect.signature(KaspaL1SettlementVerifier.verify).parameters["min_daa_depth"].default == 10
    assert inspect.signature(verify_atomic_l1_settlement).parameters["min_daa_depth"].default == 10


async def test_l1_default_depth_enforced_without_explicit_argument() -> None:
    lookup = _ok_lookup()
    lookup.virtual = DAA + 9
    assert (await _verify(lookup)).failure_reason == "insufficient_confirmations"
    lookup.virtual = DAA + 10
    assert (await _verify(lookup)).verified
    shallow = _ok_lookup()
    shallow.virtual = DAA
    functional = await verify_atomic_l1_settlement(
        shallow,
        buyer_kas_txid=TXID_A,
        swap_deposit_address=DEP_TN,
        treasury_address=TRE_TN,
        expected_swap_input_sompi=SWAP,
    )
    assert functional.failure_reason == "insufficient_confirmations"


async def test_l1_depth_zero_is_explicit_opt_out_and_never_asks_for_the_head() -> None:
    class NoHead(FakeLookup):
        async def virtual_daa_score(self) -> int:
            raise AssertionError("virtual DAA must not be queried when min_daa_depth=0")

    lookup = NoHead({TXID_A: _record([(DEP_TN, SWAP), (TRE_TN, FEE)])})
    assert (await _verify(lookup, min_daa_depth=0)).verified


async def test_l1_caller_supplied_current_daa_score_overrides_lookup() -> None:
    lookup = _ok_lookup()
    lookup.virtual = 0  # would fail if consulted
    assert (await _verify(lookup, current_daa_score=DAA + 10)).verified
    assert (await _verify(lookup, current_daa_score=DAA + 9)).failure_reason == "insufficient_confirmations"
    assert (await _verify(lookup, current_daa_score=DAA - 1)).failure_reason == "daa_score_ahead_of_virtual"


@pytest.mark.parametrize("bad", [True, -1, 1.5, "100", 1 << 64])
async def test_l1_bad_current_daa_score(bad: Any) -> None:
    assert (await _verify(_ok_lookup(), current_daa_score=bad)).failure_reason == "invalid_current_daa_score"


async def test_l1_missing_current_daa_score_fails_closed() -> None:
    class HeadlessLookup(FakeLookup):
        async def virtual_daa_score(self) -> int:
            return None  # type: ignore[return-value]

    lookup = HeadlessLookup({TXID_A: _record([(DEP_TN, SWAP), (TRE_TN, FEE)])})
    assert (await _verify(lookup)).failure_reason == "missing_current_daa_score"
    assert (await _verify(lookup, min_daa_depth=0)).verified  # no depth requested, none needed


# ---- L2: expected_sender / min_block_number

SENDER_TRON = _tron_address(OTHER_TRON_HEX)
OTHER_SENDER_TRON = _tron_address("3333333333333333333333333333333333333333")


async def test_base_expected_sender_matches_and_filters() -> None:
    logs = [_transfer_log(value=2_000_000, sender=OTHER_EVM), _transfer_log(value=9_000_000, sender=FAKE_TOKEN)]
    rpc = FakeRpc(_receipt(logs))
    for sender in (OTHER_EVM, OTHER_EVM.lower()):
        proof = await _evm(rpc, expected_sender=sender, expected_amount_atomic=2_000_000)
        assert proof.verified and proof.amount_atomic == 2_000_000  # the other sender's transfer is not counted
    underpaid = await _evm(rpc, expected_sender=OTHER_EVM, expected_amount_atomic=2_000_001)
    assert underpaid.failure_reason == "underpaid"
    assert (await _evm(rpc)).amount_atomic == 11_000_000  # no sender filter: both count


async def test_base_expected_sender_mismatch_and_dirty_from_topic() -> None:
    assert (await _evm(FakeRpc(_receipt([_transfer_log()])), expected_sender=MERCHANT_EVM)).failure_reason == (
        "no_matching_transfer"
    )
    dirty = _receipt([_transfer_log(sender_pad="0" * 23 + "1")])
    assert (await _evm(FakeRpc(dirty), expected_sender=OTHER_EVM)).failure_reason == "no_matching_transfer"
    assert (await _evm(FakeRpc(dirty))).verified  # without a sender requirement the dirty from-word is irrelevant


@pytest.mark.parametrize("sender", ["0x5AAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "nope", 5, TRON_USDT_CONTRACT, ""])
async def test_base_invalid_expected_sender(sender: Any) -> None:
    rpc = FakeRpc(_receipt([_transfer_log()]))
    proof = await _evm(rpc, expected_sender=sender)
    assert (proof.verified, proof.failure_reason) == (False, "invalid_expected_sender")
    assert rpc.calls == []


async def test_base_min_block_number() -> None:
    assert (await _evm(FakeRpc(_receipt([_transfer_log()])), min_block_number=BLOCK_EVM)).verified
    assert (await _evm(FakeRpc(_receipt([_transfer_log()])), min_block_number=0)).verified
    late = await _evm(FakeRpc(_receipt([_transfer_log()])), min_block_number=BLOCK_EVM + 1)
    assert (late.verified, late.failure_reason) == (False, "block_before_minimum")
    for bad in (-1, True, 1.5, "5"):
        rpc = FakeRpc(_receipt([_transfer_log()]))
        proof = await _evm(rpc, min_block_number=bad)
        assert (proof.failure_reason, rpc.calls) == ("invalid_min_block_number", [])


async def test_tron_expected_sender_matches_and_filters() -> None:
    logs = [_tron_log(value=2_000_000), _tron_log(value=9_000_000, sender_hex="33" * 20)]
    proof = await _tron(FakeTron(_tron_info(logs)), expected_sender=SENDER_TRON, expected_amount_atomic=2_000_000)
    assert proof.verified and proof.amount_atomic == 2_000_000
    assert (await _tron(FakeTron(_tron_info(logs)), expected_sender=SENDER_TRON)).failure_reason == "underpaid"
    other = await _tron(FakeTron(_tron_info(logs)), expected_sender=OTHER_SENDER_TRON, expected_amount_atomic=9_000_000)
    assert other.verified and other.amount_atomic == 9_000_000


async def test_tron_expected_sender_mismatch_dirty_and_invalid() -> None:
    info = _tron_info([_tron_log()])
    assert (await _tron(FakeTron(info), expected_sender=OTHER_SENDER_TRON)).failure_reason == "no_matching_transfer"
    dirty = _tron_info([_tron_log(sender_pad="f" * 24)])
    assert (await _tron(FakeTron(dirty), expected_sender=SENDER_TRON)).failure_reason == "no_matching_transfer"
    for bad in (MERCHANT_EVM, "T" + "1" * 33, 7):
        transport = FakeTron(info)
        proof = await _tron(transport, expected_sender=bad)
        assert (proof.failure_reason, transport.calls) == ("invalid_expected_sender", [])


async def test_tron_min_block_number() -> None:
    info = _tron_info([_tron_log()])
    assert (await _tron(FakeTron(info), min_block_number=TRON_BLOCK)).verified
    late = await _tron(FakeTron(info), min_block_number=TRON_BLOCK + 1)
    assert (late.verified, late.failure_reason) == (False, "block_before_minimum")
    for bad in (-1, True, 2.0):
        assert (await _tron(FakeTron(info), min_block_number=bad)).failure_reason == "invalid_min_block_number"


async def test_mock_expected_sender_and_min_block_number() -> None:
    verifier = MockDestinationVerifier()
    verifier.register_arrival(
        tx_hash="aa" * 32, recipient=MERCHANT_EVM, amount_atomic=10, sender=OTHER_EVM, block_number=50, confirmations=20
    )
    verifier.register_arrival(tx_hash="bb" * 32, recipient=MERCHANT_EVM, amount_atomic=10, block_number=50)
    common: dict[str, Any] = {"merchant_destination_address": MERCHANT_EVM, "expected_amount_atomic": 10}
    assert (await verifier.verify_arrival(tx_hash="aa" * 32, expected_sender=OTHER_EVM.lower(), **common)).verified
    wrong = await verifier.verify_arrival(tx_hash="aa" * 32, expected_sender=MERCHANT_EVM, **common)
    assert wrong.failure_reason == "no_matching_transfer"
    unknown_sender = await verifier.verify_arrival(tx_hash="bb" * 32, expected_sender=OTHER_EVM, **common)
    assert unknown_sender.failure_reason == "no_matching_transfer"
    assert (await verifier.verify_arrival(tx_hash="bb" * 32, **common)).verified
    assert (await verifier.verify_arrival(tx_hash="aa" * 32, min_block_number=50, **common)).verified
    early = await verifier.verify_arrival(tx_hash="aa" * 32, min_block_number=51, **common)
    assert early.failure_reason == "block_before_minimum"
    assert (await verifier.verify_arrival(tx_hash="aa" * 32, min_block_number=-1, **common)).failure_reason == (
        "invalid_min_block_number"
    )
    assert (await verifier.verify_arrival(tx_hash="aa" * 32, expected_sender=5, **common)).failure_reason == (  # type: ignore[arg-type]
        "invalid_expected_sender"
    )


# ---- L3: mock can never impersonate a real rail


def test_mock_is_flagged_and_refuses_real_rails_and_contracts() -> None:
    assert MockDestinationVerifier.is_mock is True and MockDestinationVerifier().is_mock is True
    assert not getattr(BaseUsdcVerifier(FakeRpc(None)), "is_mock", False)
    assert not getattr(TronUsdtVerifier(FakeTron({})), "is_mock", False)
    assert {"base_usdc", "base_usdt", "bnb_bep20_usdt", "solana_spl_usdt", "tron_trc20_usdt"} == FORBIDDEN_RAILS
    for rail in ("base_usdc", "BASE_USDC", " tron_trc20_usdt ", "Tron_TRC20_USDT"):
        with pytest.raises(ValueError):
            MockDestinationVerifier(rail=rail)
    for contract in (BASE_USDC_CONTRACT, BASE_USDC_CONTRACT.lower(), BASE_USDC_CONTRACT.upper().replace("0X", "0x")):
        with pytest.raises(ValueError):
            MockDestinationVerifier(token_contract=contract)
    with pytest.raises(ValueError):
        MockDestinationVerifier(token_contract=TRON_USDT_CONTRACT)
    for empty in ("", "  "):
        with pytest.raises(ValueError):
            MockDestinationVerifier(rail=empty)
    assert BASE_USDC_CONTRACT.lower() in FORBIDDEN_TOKEN_CONTRACTS
    custom = MockDestinationVerifier(rail="mock-tn10", token_contract="mock-usdt")  # noqa: S106
    assert custom.rail == "mock-tn10"


# ---- N2: mock tx hash 0x normalisation


async def test_mock_tx_hash_0x_prefix_is_optional_and_normalised() -> None:
    verifier = MockDestinationVerifier()
    bare = "5e" * 32
    verifier.register_arrival(tx_hash="0x" + bare, recipient=MERCHANT_EVM, amount_atomic=3)
    verifier.register_arrival(tx_hash=bare.upper(), recipient=MERCHANT_EVM, amount_atomic=3)  # same tx: idempotent
    for spelling in (bare, "0x" + bare, "0X" + bare.upper()):
        proof = await verifier.verify_arrival(
            tx_hash=spelling, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=3
        )
        assert proof.verified and proof.tx_hash == bare
    for bad in ("0x" + bare[:-1], "00x" + bare, "x" + bare, " " + bare):
        proof = await verifier.verify_arrival(
            tx_hash=bad, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=3
        )
        assert proof.failure_reason == "invalid_tx_hash"


# ---- L4: strict ASCII decimal grammar


@pytest.mark.parametrize(
    "bad",
    ["1_0", "١٢٣", "1e3", "1E3", "+1", "-1", " 1", "1 ", "1.", ".5", "1\n", "１２３", "0x10", "1,5", "1..2", "NaN"],
)
def test_usdc_decimal_rejects_non_plain_ascii_strings(bad: str) -> None:
    with pytest.raises(SettlementVerificationError) as info:
        usdc_decimal_to_atomic(bad, rounding="up")
    assert info.value.code == "invalid_amount"


def test_usdc_decimal_accepts_plain_ascii_forms() -> None:
    assert usdc_decimal_to_atomic("007.50") == 7_500_000
    assert usdc_decimal_to_atomic("0.000001") == 1
    assert usdc_decimal_to_atomic(Decimal("1E-6")) == 1  # a real Decimal is trusted; only strings are re-parsed


# ---- L5: endpoint URL validation


@pytest.mark.parametrize(
    "url",
    [
        "https://rpc.example.com",
        "https://rpc.example.com/v2/key",
        "https://rpc.example.com:8443/x?y=1",
        "http://127.0.0.1:8545",
        "http://localhost:8545/",
        "http://[::1]:8545",
        "https://127.0.0.1:8545",
    ],
)
def test_endpoint_url_accepts(url: str) -> None:
    assert validate_endpoint_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "https://169.254.169.254",
        "https://169.254.0.1",
        "https://[fe80::1]/",
        "https://[::ffff:169.254.169.254]/",
        "http://metadata.google.internal/",
        "http://2852039166/",
        "http://0xa9fea9fe/",
        "http://0.0.0.0/",
        "file:///etc/passwd",
        "ftp://rpc.example.com",
        "ws://rpc.example.com",
        "gopher://rpc.example.com",
        "https://user:pass@rpc.example.com",
        "https://user@rpc.example.com",
        "https://:pw@rpc.example.com",
        "https://rpc.example.com#frag",
        "https://",
        "https:///path",
        "//rpc.example.com",
        "rpc.example.com",
        "http://rpc.example.com",
        "http://127.0.0.1.evil.com",
        "https://rpc.example.com:99999",
        "https://rpc.example .com",
        "https://rpc.example.com\\@evil.com",
        "https://rpc.exämple.com",
        "",
        None,
        42,
        "https://" + "a" * 3000,
    ],
)
def test_endpoint_url_rejects(url: Any) -> None:
    with pytest.raises(SettlementVerificationError) as info:
        validate_endpoint_url(url)
    assert info.value.code == "invalid_url"


def test_endpoint_url_loopback_http_can_be_disabled_and_query_forbidden_on_request() -> None:
    with pytest.raises(SettlementVerificationError):
        validate_endpoint_url("http://127.0.0.1:8545", allow_loopback_http=False)
    with pytest.raises(SettlementVerificationError):
        validate_endpoint_url("https://rpc.example.com/?k=1", allow_query=False)


def test_all_http_adapters_validate_their_urls() -> None:
    for bad in (
        "http://rpc.example.com",
        "https://u:p@rpc.example.com",
        "http://169.254.169.254",
        "file:///x",
        "ftp://x.y",
    ):
        with pytest.raises(SettlementVerificationError):
            HttpxJsonRpcTransport(bad)
        with pytest.raises(SettlementVerificationError):
            HttpxTronTransport(bad)
        with pytest.raises(SettlementVerificationError):
            RestKaspaTxLookup(base_url=bad)
    with pytest.raises(SettlementVerificationError):
        HttpxTronTransport("https://tron.example.com/?apikey=x")  # a base URL carries no query
    HttpxJsonRpcTransport("https://base.example.com/v2/key")
    RestKaspaTxLookup(network="kaspa:mainnet")  # built-in default bases validate too


def test_tron_api_key_never_over_cleartext_unless_loopback() -> None:
    with pytest.raises(SettlementVerificationError):
        HttpxTronTransport("http://tron.example.com", api_key="k")
    HttpxTronTransport("http://127.0.0.1:8090", api_key="k")
    HttpxTronTransport("https://tron.example.com", api_key="k")
    for bad_key in ("a b", "k\r\nX: y", "x" * 300, 5):
        with pytest.raises(SettlementVerificationError):
            HttpxTronTransport("https://tron.example.com", api_key=bad_key)  # type: ignore[arg-type]


# ---- L6: Tron solidity path enforcement + genesis pinning


@pytest.mark.parametrize(
    "kw",
    [
        {"tx_info_path": "/wallet/gettransactioninfobyid"},
        {"now_block_path": "/wallet/getnowblock"},
        {"tx_info_path": "/walletsolidity/../wallet/gettransactioninfobyid"},
        {"tx_info_path": "/walletsolidityx/gettransactioninfobyid"},
        {"genesis_block_path": "/wallet/getblockbynum"},
    ],
)
def test_tron_rejects_unsolidified_or_odd_paths(kw: dict[str, str]) -> None:
    with pytest.raises(SettlementVerificationError):
        TronUsdtVerifier(FakeTron({}), **kw)  # type: ignore[arg-type]


def test_tron_allow_unsolidified_is_an_explicit_opt_in() -> None:
    TronUsdtVerifier(
        FakeTron({}),
        tx_info_path="/wallet/gettransactioninfobyid",
        now_block_path="/wallet/getnowblock",
        allow_unsolidified=True,
    )
    with pytest.raises(SettlementVerificationError):
        TronUsdtVerifier(FakeTron({}), tx_info_path="/wallet/../x", allow_unsolidified=True)
    with pytest.raises(SettlementVerificationError):
        TronUsdtVerifier(FakeTron({}), allow_unsolidified="yes")  # type: ignore[arg-type]


async def test_tron_genesis_pin_matches_and_is_cached() -> None:
    transport = FakeTron(_tron_info([_tron_log()]))
    verifier = TronUsdtVerifier(transport, expected_genesis_block_id=TRON_MAINNET_GENESIS_BLOCK_ID.upper())
    args: dict[str, Any] = {
        "tx_hash": TX_TRON,
        "merchant_destination_address": MERCHANT_TRON,
        "expected_amount_atomic": 7_500_000,
        "min_confirmations": 20,
    }
    assert (await verifier.verify_arrival(**args)).verified
    assert (await verifier.verify_arrival(**args)).verified
    genesis_calls = [call for call in transport.calls if call[0].endswith("getblockbynum")]
    assert genesis_calls == [("/walletsolidity/getblockbynum", {"num": 0})]


async def test_tron_genesis_mismatch_fails_closed_and_is_not_cached() -> None:
    other = {"blockID": "00" * 8 + "ab" * 24}
    transport = FakeTron(_tron_info([_tron_log()]), genesis=[other, {"blockID": TRON_MAINNET_GENESIS_BLOCK_ID}])
    verifier = TronUsdtVerifier(transport, expected_genesis_block_id=TRON_MAINNET_GENESIS_BLOCK_ID)
    args: dict[str, Any] = {
        "tx_hash": TX_TRON,
        "merchant_destination_address": MERCHANT_TRON,
        "expected_amount_atomic": 1,
    }
    first = await verifier.verify_arrival(**args)
    assert (first.verified, first.failure_reason) == (False, "genesis_mismatch")
    assert not [c for c in transport.calls if c[0].endswith("gettransactioninfobyid")]
    assert (await verifier.verify_arrival(**args)).verified
    for garbage in ({}, {"blockID": 5}, "text", None):
        bad = TronUsdtVerifier(
            FakeTron(_tron_info([_tron_log()]), genesis=garbage if garbage is not None else {"blockID": None}),
            expected_genesis_block_id=TRON_MAINNET_GENESIS_BLOCK_ID,
        )
        assert (await bad.verify_arrival(**args)).failure_reason == "genesis_mismatch"


def test_tron_genesis_constructor_validation_and_constant() -> None:
    assert TRON_MAINNET_GENESIS_BLOCK_ID == "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc"
    for bad in ("abc", "zz" * 32, 5):
        with pytest.raises(SettlementVerificationError):
            TronUsdtVerifier(FakeTron({}), expected_genesis_block_id=bad)  # type: ignore[arg-type]


# ---- N1: no raw exception text (keyed RPC URLs) in errors


SECRET_URL = "https://rpc.example.com/v2/SECRETKEY123"


def _leaky(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {request.url} with SECRETKEY123", request=request)


async def test_base_transport_errors_do_not_leak_urls() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_leaky)) as client:
        transport = HttpxJsonRpcTransport(SECRET_URL, client=client)
        with pytest.raises(SettlementVerificationError) as info:
            await transport.call("eth_chainId", [])
        assert "SECRETKEY123" not in str(info.value) and "ConnectError" in info.value.message
        proof = await BaseUsdcVerifier(transport).verify_arrival(
            tx_hash=TX_EVM, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=1
        )
    assert proof.failure_reason == "rpc_unavailable" and "SECRETKEY123" not in repr(proof)


async def test_tron_transport_errors_do_not_leak_urls() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_leaky)) as client:
        transport = HttpxTronTransport(SECRET_URL, client=client, api_key="SECRETKEY123")
        with pytest.raises(SettlementVerificationError) as info:
            await transport.post("/walletsolidity/getnowblock", {})
    assert "SECRETKEY123" not in str(info.value) and "ConnectError" in info.value.message


async def test_kaspa_rest_errors_do_not_leak_urls() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_leaky)) as client:
        lookup = RestKaspaTxLookup(base_url=SECRET_URL, client=client)
        with pytest.raises(SettlementVerificationError) as info:
            await lookup.get_transaction(TXID_A, addresses=())
        proof = await KaspaL1SettlementVerifier(lookup).verify(
            buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
        )
    assert "SECRETKEY123" not in str(info.value) and "ConnectError" in info.value.message
    assert proof.failure_reason == "lookup_unavailable" and "SECRETKEY123" not in repr(proof)


# ---- N3: response size cap


async def _oversized_streaming() -> Any:
    chunk = b" " * 65536
    for _ in range(MAX_RESPONSE_BYTES // len(chunk) + 2):
        yield chunk


@pytest.mark.parametrize("mode", ["content_length", "streamed_without_length"])
async def test_response_size_cap_on_all_three_adapters(mode: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "content_length":
            return httpx.Response(200, content=b" " * (MAX_RESPONSE_BYTES + 1))
        return httpx.Response(200, content=_oversized_streaming())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evm = await BaseUsdcVerifier(HttpxJsonRpcTransport("https://base.example.com", client=client)).verify_arrival(
            tx_hash=TX_EVM, merchant_destination_address=MERCHANT_EVM, expected_amount_atomic=1
        )
        tron = await TronUsdtVerifier(HttpxTronTransport("https://tron.example.com", client=client)).verify_arrival(
            tx_hash=TX_TRON, merchant_destination_address=MERCHANT_TRON, expected_amount_atomic=1
        )
        kaspa = await KaspaL1SettlementVerifier(
            RestKaspaTxLookup(base_url="https://indexer.example.com", client=client)
        ).verify(
            buyer_kas_txid=TXID_A, swap_deposit_address=DEP_TN, treasury_address=TRE_TN, expected_swap_input_sompi=SWAP
        )
    assert (evm.verified, evm.failure_reason) == (False, "response_too_large")
    assert (tron.verified, tron.failure_reason) == (False, "response_too_large")
    assert (kaspa.verified, kaspa.failure_reason) == (False, "response_too_large")


async def test_response_exactly_at_cap_is_read_then_parsed() -> None:
    padding = b" " * (MAX_RESPONSE_BYTES - len(b'{"jsonrpc":"2.0","id":1,"result":"0x2105"}'))
    body = b'{"jsonrpc":"2.0","id":1,"result":"0x2105"}' + padding
    assert len(body) == MAX_RESPONSE_BYTES
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))) as client:
        assert (
            await HttpxJsonRpcTransport("https://base.example.com", client=client).call("eth_chainId", []) == "0x2105"
        )


# ---- N4: strict integer JSON-RPC id


@pytest.mark.parametrize("bad_id", [1.0, True, "1", None, [1], {"id": 1}])
async def test_jsonrpc_reply_id_must_be_an_exact_int(bad_id: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": bad_id, "result": "0x2105"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxJsonRpcTransport("https://base.example.com", client=client)
        with pytest.raises(SettlementVerificationError) as info:
            await transport.call("eth_chainId", [])
    assert info.value.code == "malformed_reply"


async def test_jsonrpc_reply_id_exact_int_accepted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x2105"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxJsonRpcTransport("https://base.example.com", client=client)
        assert await transport.call("eth_chainId", []) == "0x2105"
        assert await transport.call("eth_chainId", []) == "0x2105"  # id advances; each reply must echo its own id
