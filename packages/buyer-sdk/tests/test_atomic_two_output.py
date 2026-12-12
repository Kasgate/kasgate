"""Wave 4C PR-4C-3: the Buyer SDK's atomic 2-output Kaspa L1 payment helper (KasGate Pay stablecoin settlements).

Output 1 pays exactly swap_input_sompi to the swap deposit address, Output 2 exactly protocol_fee_sompi to the
KasGate treasury, change (if any) goes last back to the buyer. Everything is offline: real kaspa==2.1.0 signing,
fake UTXO providers and fake submitters (no gateway, no fastapi, no node).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import kaspa
import pytest
from conftest import PAYER, PAYER_KEY, TREASURY, address_of, make_utxo

import kasgate_client as sdk
from kasgate_client.atomic import (
    MAX_U64,
    AtomicTwoOutputPayment,
    build_atomic_two_output_transaction,
    pay_atomic_two_output,
    validate_atomic_two_output,
    verify_atomic_layout,
)

KAS = 100_000_000
DEPOSIT_KEY = "0d" * 32  # the gateway MockSwapProvider's fixed testnet-10 deposit key
DEPOSIT = address_of(DEPOSIT_KEY)
PAYER_MAIN = address_of(PAYER_KEY, "mainnet")
DEPOSIT_MAIN = address_of(DEPOSIT_KEY, "mainnet")
TREASURY_MAIN = address_of(
    "d7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef", "mainnet"
)
SWAP = 8_040_201_006  # an odd, non-round swap input (no rounding allowed anywhere)
FEE = 120_603_016  # ceil(1.5 %) of SWAP
TN10 = "kaspa:testnet-10"
MAINNET = "kaspa:mainnet"


def _script(address: str) -> str:
    return str(kaspa.pay_to_address_script(kaspa.Address(address)).script)


def _build(
    amounts: list[int], *, network: str = TN10, payer: str = PAYER, **kw: Any
) -> AtomicTwoOutputPayment:
    params: dict[str, Any] = {
        "private_key": kaspa.PrivateKey(PAYER_KEY),
        "network": network,
        "utxo_entries": [
            make_utxo(i, amount, payer) for i, amount in enumerate(amounts)
        ],
        "deposit_address": DEPOSIT if network == TN10 else DEPOSIT_MAIN,
        "swap_input_sompi": SWAP,
        "treasury_address": TREASURY if network == TN10 else TREASURY_MAIN,
        "protocol_fee_sompi": FEE,
    }
    params.update(kw)
    return build_atomic_two_output_transaction(**params)


def _validate(**kw: Any) -> tuple[str, int, str, int]:
    params: dict[str, Any] = {
        "network": TN10,
        "deposit_address": DEPOSIT,
        "swap_input_sompi": SWAP,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": FEE,
        "payer_address": PAYER,
    }
    params.update(kw)
    return validate_atomic_two_output(**params)


# ---------------------------------------------------------------- construction: exact 2-output split


def test_builds_one_signed_transaction_with_exact_outputs_in_order_and_change_last() -> (
    None
):
    payment = _build([100 * KAS])
    tx = payment.transaction
    outputs = tx.outputs
    assert len(outputs) == 3
    assert (outputs[0].value, outputs[0].script_public_key.script) == (
        SWAP,
        _script(DEPOSIT),
    )
    assert (outputs[1].value, outputs[1].script_public_key.script) == (
        FEE,
        _script(TREASURY),
    )
    assert outputs[2].script_public_key.script == _script(PAYER)
    assert payment.change_sompi == outputs[2].value >= sdk.DEFAULT_MIN_CHANGE_SOMPI
    assert payment.swap_input_sompi == SWAP and payment.protocol_fee_sompi == FEE
    assert payment.total_buyer_sompi == SWAP + FEE
    # Exact preservation: inputs == Output 1 + Output 2 + change + network fee, to the sompi.
    assert 100 * KAS == SWAP + FEE + payment.change_sompi + payment.network_fee_sompi
    assert 0 < payment.network_fee_sompi <= sdk.DEFAULT_MAX_NETWORK_FEE_SOMPI
    assert (
        payment.tx_id
        == tx.id
        == str(kaspa.Transaction.from_dict(tx.to_dict()).finalize())
    )
    assert payment.payer_address == PAYER and payment.deposit_address == DEPOSIT
    assert payment.treasury_address == TREASURY
    assert payment.spent_outpoints == (("aa" * 31 + "00", 0),)
    assert payment.change_entry is not None and payment.change_entry["outpoint"] == {
        "transactionId": payment.tx_id,
        "index": 2,
    }
    assert tx.payload == ""  # no payload unless the caller binds one
    assert all(i.signature_script_as_hex for i in tx.inputs)


@pytest.mark.parametrize(
    ("swap", "fee"),
    [
        (SWAP + 1, FEE + 1),
        (30_000_000, 20_000_000),
        (123_456_789_012, 1_851_851_836),
        (5 * KAS + 7, 20_000_001),
    ],
)
def test_exact_sompi_split_is_preserved_without_rounding(swap: int, fee: int) -> None:
    payment = _build(
        [swap + fee + 10 * KAS], swap_input_sompi=swap, protocol_fee_sompi=fee
    )
    outputs = payment.transaction.outputs
    assert (outputs[0].value, outputs[1].value) == (swap, fee)
    assert (
        swap + fee + 10 * KAS
        == swap + fee + payment.change_sompi + payment.network_fee_sompi
    )


def test_mainnet_prefix_builds_on_kaspa_mainnet() -> None:
    payment = _build([100 * KAS], network=MAINNET, payer=PAYER_MAIN)
    outputs = payment.transaction.outputs
    assert payment.payer_address == PAYER_MAIN and PAYER_MAIN.startswith("kaspa:")
    assert outputs[0].value == SWAP and outputs[0].script_public_key.script == _script(
        DEPOSIT_MAIN
    )
    assert outputs[1].value == FEE and outputs[1].script_public_key.script == _script(
        TREASURY_MAIN
    )
    assert outputs[2].script_public_key.script == _script(PAYER_MAIN)


def test_an_optional_payload_is_bound_into_the_transaction() -> None:
    payment = _build([100 * KAS], payload=b"kasgate:swap:v1:test")
    assert bytes.fromhex(payment.transaction.payload) == b"kasgate:swap:v1:test"
    with pytest.raises(sdk.ConfigurationError):
        _build([100 * KAS], payload="not-bytes")


def test_small_change_adds_an_input_and_is_never_donated_to_the_miner() -> None:
    needed = SWAP + FEE
    small = needed + 1_000_000  # alone: change below 0.3 KAS after the network fee
    with pytest.raises(sdk.DustChangeError):
        _build([small])
    payment = _build([small, 1 * KAS])
    assert len(payment.transaction.inputs) == 2
    assert payment.change_sompi >= sdk.DEFAULT_MIN_CHANGE_SOMPI
    assert small + 1 * KAS == needed + payment.change_sompi + payment.network_fee_sompi


def test_insufficient_funds_foreign_utxos_and_fee_cap_fail_closed() -> None:
    with pytest.raises(sdk.InsufficientFundsError):
        _build([SWAP])
    with pytest.raises(sdk.InsufficientFundsError):
        _build([])
    with pytest.raises(sdk.TransactionBuildError):
        _build([100 * KAS], utxo_entries=[make_utxo(0, 100 * KAS, DEPOSIT)])
    with pytest.raises(sdk.NetworkFeeTooHighError):
        _build([100 * KAS], max_network_fee_sompi=1)


# ---------------------------------------------------------------- the built layout is re-verified (tamper detection)


def test_layout_verifier_rejects_tampered_swapped_merged_and_rounded_outputs() -> None:
    payment = _build([100 * KAS])
    tx = payment.transaction
    good = [(DEPOSIT, SWAP), (TREASURY, FEE)]
    verify_atomic_layout(tx, outputs=good, payer_address=PAYER)
    tampered = [
        [(DEPOSIT, SWAP - 1), (TREASURY, FEE)],  # Output 1 short by 1 sompi
        [(DEPOSIT, SWAP), (TREASURY, FEE - 1)],  # Output 2 short by 1 sompi
        [(DEPOSIT, SWAP + 1), (TREASURY, FEE)],
        [(TREASURY, FEE), (DEPOSIT, SWAP)],  # swapped outputs
        [(DEPOSIT, FEE), (TREASURY, SWAP)],  # swapped amounts
        [(TREASURY, SWAP), (DEPOSIT, FEE)],  # swapped addresses
        [(DEPOSIT, SWAP + FEE), (TREASURY, 0)],  # fee merged into Output 1
        [(PAYER, SWAP), (TREASURY, FEE)],
    ]
    for outputs in tampered:
        with pytest.raises(sdk.TransactionBuildError):
            verify_atomic_layout(tx, outputs=outputs, payer_address=PAYER)
    with pytest.raises(sdk.TransactionBuildError):
        verify_atomic_layout(
            tx, outputs=good, payer_address=DEPOSIT
        )  # change to someone else
    with pytest.raises(sdk.TransactionBuildError):
        verify_atomic_layout(tx, outputs=good, payer_address=PAYER, payload=b"x")
    with pytest.raises(sdk.TransactionBuildError):
        verify_atomic_layout(
            tx,
            outputs=good,
            payer_address=PAYER,
            min_change_sompi=payment.change_sompi + 1,
        )


# ---------------------------------------------------------------- fail-closed validation: amounts


BAD_AMOUNTS: list[Any] = [
    0,
    -1,
    -SWAP,
    True,
    False,
    1.0,
    20_000_000.0,
    float("nan"),
    float("inf"),
    "20000000",
    None,
    Decimal(20000000),
    b"1",
    MAX_U64 + 1,
    2**80,
]


@pytest.mark.parametrize("bad", BAD_AMOUNTS, ids=repr)
@pytest.mark.parametrize("field", ["swap_input_sompi", "protocol_fee_sompi"])
def test_amounts_must_be_strict_positive_u64_ints(field: str, bad: Any) -> None:
    with pytest.raises(sdk.ConfigurationError):
        _validate(**{field: bad})
    with pytest.raises(sdk.ConfigurationError):
        _build([100 * KAS], **{field: bad})


def test_sum_overflow_floor_and_total_cap_are_refused() -> None:
    with pytest.raises(sdk.ConfigurationError):
        _validate(swap_input_sompi=MAX_U64, protocol_fee_sompi=FEE)
    assert (
        _validate(swap_input_sompi=MAX_U64 - FEE, protocol_fee_sompi=FEE)[1]
        == MAX_U64 - FEE
    )
    for kw in ({"swap_input_sompi": 19_999_999}, {"protocol_fee_sompi": 19_999_999}):
        with pytest.raises(sdk.TransactionBuildError):
            _validate(**kw)
    assert (
        _validate(swap_input_sompi=1, protocol_fee_sompi=1, min_output_sompi=1)[1] == 1
    )
    with pytest.raises(sdk.TransactionBuildError):
        _validate(max_total_sompi=SWAP + FEE - 1)
    assert _validate(max_total_sompi=SWAP + FEE) == (DEPOSIT, SWAP, TREASURY, FEE)
    for bad in (0, True, 1.5):
        with pytest.raises(sdk.ConfigurationError):
            _validate(max_total_sompi=bad)
    for bad_floor in (0, True, -5):
        with pytest.raises(sdk.ConfigurationError):
            _validate(min_output_sompi=bad_floor)


# ---------------------------------------------------------------- fail-closed validation: addresses and network


def _flip_last(address: str) -> str:
    return address[:-1] + ("q" if address[-1] != "q" else "p")


BAD_ADDRESSES: list[Any] = [
    "",
    "   ",
    None,
    123,
    " " + DEPOSIT,
    DEPOSIT + " ",
    DEPOSIT + "\n",
    DEPOSIT[:20] + " " + DEPOSIT[20:],
    DEPOSIT.upper(),
    DEPOSIT[:12] + DEPOSIT[12:].upper(),
    DEPOSIT_MAIN,  # mainnet prefix on testnet-10
    DEPOSIT.split(":", 1)[1],  # no prefix
    "bitcoin:" + DEPOSIT.split(":", 1)[1],
    _flip_last(DEPOSIT),  # bad checksum
    DEPOSIT[:-1],  # truncated
    DEPOSIT[:-1] + "b",  # 'b' is not in the bech32 charset
]


@pytest.mark.parametrize("bad", BAD_ADDRESSES, ids=repr)
@pytest.mark.parametrize("field", ["deposit_address", "treasury_address"])
def test_addresses_must_be_valid_on_the_active_network(field: str, bad: Any) -> None:
    with pytest.raises(sdk.ConfigurationError):
        _validate(**{field: bad})


def test_cross_network_prefixes_are_refused_both_ways() -> None:
    assert _validate(
        network=MAINNET,
        deposit_address=DEPOSIT_MAIN,
        treasury_address=TREASURY_MAIN,
        payer_address=None,
    )
    for kw in (
        {"deposit_address": DEPOSIT},
        {"treasury_address": TREASURY},
        {"deposit_address": DEPOSIT, "treasury_address": TREASURY},
    ):
        with pytest.raises(sdk.ConfigurationError):
            _validate(
                network=MAINNET,
                **{
                    "deposit_address": DEPOSIT_MAIN,
                    "treasury_address": TREASURY_MAIN,
                    **kw,
                },
            )
    with pytest.raises(sdk.ConfigurationError):
        _build([100 * KAS], network=MAINNET, payer=PAYER_MAIN, deposit_address=DEPOSIT)
    for network in ("kaspa:testnet-11", "testnet-10", "mainnet", "", "kaspa:devnet"):
        with pytest.raises(sdk.ConfigurationError):
            _validate(network=network)


def test_deposit_treasury_and_payer_must_all_differ() -> None:
    with pytest.raises(sdk.ConfigurationError, match="differ"):
        _validate(treasury_address=DEPOSIT)
    with pytest.raises(sdk.ConfigurationError, match="buyer"):
        _validate(deposit_address=PAYER)
    with pytest.raises(sdk.ConfigurationError, match="buyer"):
        _validate(treasury_address=PAYER)
    with pytest.raises(sdk.ConfigurationError):
        _build([100 * KAS], deposit_address=PAYER)


# ---------------------------------------------------------------- broadcast (top-level helper)


class Recorder:
    def __init__(
        self,
        utxos: list[dict[str, Any]],
        *,
        reported: str | None = None,
        fail: Exception | None = None,
    ):
        self.utxos = utxos
        self.reported = reported
        self.fail = fail
        self.fetched: list[str] = []
        self.submitted: list[Any] = []

    async def provider(self, address: str) -> list[dict[str, Any]]:
        self.fetched.append(address)
        return list(self.utxos)

    async def submit(self, tx: Any) -> str:
        self.submitted.append(tx)
        if self.fail is not None:
            raise self.fail
        return self.reported if self.reported is not None else str(tx.id)


async def _pay(rec: Recorder, **kw: Any) -> AtomicTwoOutputPayment:
    params: dict[str, Any] = {
        "private_key": kaspa.PrivateKey(PAYER_KEY),
        "network": TN10,
        "utxo_provider": rec.provider,
        "submit": rec.submit,
        "deposit_address": DEPOSIT,
        "swap_input_sompi": SWAP,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": FEE,
    }
    params.update(kw)
    return await pay_atomic_two_output(**params)


async def test_top_level_helper_builds_signs_and_broadcasts_exactly_one_transaction() -> (
    None
):
    rec = Recorder([make_utxo(0, 100 * KAS)])
    payment = await _pay(rec)
    assert rec.fetched == [PAYER] and len(rec.submitted) == 1
    assert rec.submitted[0].id == payment.tx_id
    assert [o.value for o in rec.submitted[0].outputs[:2]] == [SWAP, FEE]


async def test_top_level_helper_validates_before_fetching_signing_or_broadcasting() -> (
    None
):
    for kw in (
        {"swap_input_sompi": 0},
        {"protocol_fee_sompi": True},
        {"deposit_address": TREASURY},
        {"treasury_address": DEPOSIT_MAIN},
        {"deposit_address": " " + DEPOSIT},
        {"max_total_sompi": 1},
        {"network": "kaspa:simnet"},
    ):
        rec = Recorder([make_utxo(0, 100 * KAS)])
        with pytest.raises((sdk.ConfigurationError, sdk.TransactionBuildError)):
            await _pay(rec, **kw)
        assert rec.fetched == [] and rec.submitted == [], kw


async def test_a_node_reporting_another_txid_fails_closed() -> None:
    rec = Recorder([make_utxo(0, 100 * KAS)], reported="ff" * 32)
    with pytest.raises(sdk.RpcError):
        await _pay(rec)


# ---------------------------------------------------------------- KasGateClient.pay_atomic_two_output


def _client(rec: Recorder, network: str = TN10, **kw: Any) -> sdk.KasGateClient:
    kw.setdefault(
        "max_price_sompi", 1_000 * KAS
    )  # the default 20 KAS circuit breaker is below a typical swap
    return sdk.KasGateClient(
        PAYER_KEY,
        network=network,
        **kw,
        utxo_provider=rec.provider,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(500))
        ),
    )


async def test_client_pays_and_chains_its_change_into_the_next_payment() -> None:
    rec = Recorder([make_utxo(0, 200 * KAS)])
    async with _client(rec) as client:
        first = await client.pay_atomic_two_output(
            deposit_address=DEPOSIT,
            swap_input_sompi=SWAP,
            treasury_address=TREASURY,
            protocol_fee_sompi=FEE,
            submit=rec.submit,
        )
        assert [o.value for o in first.transaction.outputs[:2]] == [SWAP, FEE]
        # The confirmed set still lists the spent UTXO: the ledger hides it and offers the unconfirmed change.
        second = await client.pay_atomic_two_output(
            deposit_address=DEPOSIT,
            swap_input_sompi=SWAP + 1,
            treasury_address=TREASURY,
            protocol_fee_sompi=FEE + 1,
            submit=rec.submit,
        )
    assert second.spent_outpoints == ((first.tx_id, 2),)
    assert [o.value for o in second.transaction.outputs[:2]] == [SWAP + 1, FEE + 1]
    assert len(rec.submitted) == 2


async def test_client_on_mainnet_uses_kaspa_prefixes_and_refuses_testnet_addresses() -> (
    None
):
    rec = Recorder([make_utxo(0, 100 * KAS, PAYER_MAIN)])
    async with _client(rec, MAINNET) as client:
        assert client.address == PAYER_MAIN
        with pytest.raises(sdk.ConfigurationError):
            await client.pay_atomic_two_output(
                deposit_address=DEPOSIT,
                swap_input_sompi=SWAP,
                treasury_address=TREASURY_MAIN,
                protocol_fee_sompi=FEE,
                submit=rec.submit,
            )
        assert rec.fetched == []
        payment = await client.pay_atomic_two_output(
            deposit_address=DEPOSIT_MAIN,
            swap_input_sompi=SWAP,
            treasury_address=TREASURY_MAIN,
            protocol_fee_sompi=FEE,
            submit=rec.submit,
        )
    assert payment.transaction.outputs[0].script_public_key.script == _script(
        DEPOSIT_MAIN
    )


async def test_client_with_a_custom_provider_needs_an_explicit_submitter() -> None:
    rec = Recorder([make_utxo(0, 100 * KAS)])
    async with _client(rec) as client:
        with pytest.raises(sdk.ConfigurationError, match="submit"):
            await client.pay_atomic_two_output(
                deposit_address=DEPOSIT,
                swap_input_sompi=SWAP,
                treasury_address=TREASURY,
                protocol_fee_sompi=FEE,
            )
    assert rec.fetched == []


async def test_client_quarantines_inputs_when_the_broadcast_outcome_is_unknown() -> (
    None
):
    rec = Recorder(
        [make_utxo(0, 100 * KAS), make_utxo(1, 100 * KAS)],
        fail=sdk.RpcError("connection reset"),
    )
    async with _client(rec) as client:
        with pytest.raises(sdk.RpcError):
            await client.pay_atomic_two_output(
                deposit_address=DEPOSIT,
                swap_input_sompi=SWAP,
                treasury_address=TREASURY,
                protocol_fee_sompi=FEE,
                submit=rec.submit,
            )
        first_inputs = {
            (str(i.previous_outpoint.transaction_id), int(i.previous_outpoint.index))
            for i in rec.submitted[0].inputs
        }
        rec.fail = None
        retry = await client.pay_atomic_two_output(
            deposit_address=DEPOSIT,
            swap_input_sompi=SWAP,
            treasury_address=TREASURY,
            protocol_fee_sompi=FEE,
            submit=rec.submit,
        )
    assert not first_inputs & set(
        retry.spent_outpoints
    )  # never double-spends a possibly broadcast input


async def test_client_enforces_max_price_sompi_by_default_and_max_total_never_loosens_it() -> (
    None
):
    big_swap, big_fee = 5_075_000_000, 76_125_000  # 50.75 KAS + its 1.5 % fee
    rec = Recorder([make_utxo(0, 1_000 * KAS)])
    kwargs: dict[str, Any] = {
        "deposit_address": DEPOSIT,
        "swap_input_sompi": big_swap,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": big_fee,
        "submit": rec.submit,
    }
    async with _client(rec, max_price_sompi=KAS // 2) as client:
        with pytest.raises(sdk.PriceCapExceededError) as caught:
            await client.pay_atomic_two_output(**kwargs)
        assert (caught.value.amount_sompi, caught.value.cap_sompi) == (
            big_swap + big_fee,
            KAS // 2,
        )
        with pytest.raises(
            sdk.PriceCapExceededError
        ):  # a looser max_total_sompi cannot raise the client's cap
            await client.pay_atomic_two_output(**kwargs, max_total_sompi=10_000 * KAS)
    assert rec.fetched == [] and rec.submitted == []
    async with _client(rec) as client:  # default 20 KAS breaker
        client_default = sdk.KasGateClient(PAYER_KEY, utxo_provider=rec.provider)
        try:
            with pytest.raises(sdk.PriceCapExceededError):
                await client_default.pay_atomic_two_output(**kwargs)
        finally:
            await client_default.aclose()
        with pytest.raises(
            sdk.TransactionBuildError
        ):  # an explicit tighter max_total_sompi still applies
            await client.pay_atomic_two_output(
                **kwargs, max_total_sompi=big_swap + big_fee - 1
            )
        payment = await client.pay_atomic_two_output(
            **kwargs, max_total_sompi=big_swap + big_fee
        )
    assert payment.total_buyer_sompi == big_swap + big_fee
    assert rec.fetched == [PAYER] and len(rec.submitted) == 1


def test_verify_atomic_layout_rejects_non_native_transactions_and_covenant_outputs() -> (
    None
):
    payment = _build([100 * KAS])
    good = [(DEPOSIT, SWAP), (TREASURY, FEE)]
    verify_atomic_layout(payment.transaction, outputs=good, payer_address=PAYER)
    base = payment.transaction.to_dict()
    versioned = kaspa.Transaction.from_dict({**base, "version": 1})
    with pytest.raises(sdk.TransactionBuildError, match="version-0"):
        verify_atomic_layout(versioned, outputs=good, payer_address=PAYER)
    gassy = kaspa.Transaction.from_dict({**base, "gas": 7})
    with pytest.raises(sdk.TransactionBuildError, match="version-0"):
        verify_atomic_layout(gassy, outputs=good, payer_address=PAYER)
    bound = [dict(o) for o in base["outputs"]]
    bound[0]["covenant"] = {"authorizingInput": 0, "covenantId": "11" * 32}
    covenant = kaspa.Transaction.from_dict({**base, "outputs": bound})
    with pytest.raises(sdk.TransactionBuildError, match="covenant"):
        verify_atomic_layout(covenant, outputs=good, payer_address=PAYER)


class _FakeRpc:
    def __init__(
        self, network_id: str, fail: Exception | None = None, reported: str = "ab" * 32
    ) -> None:
        self.network_id = network_id
        self.fail = fail
        self.reported = reported
        self.submitted: list[Any] = []

    async def get_server_info(self) -> dict[str, Any]:
        return {"networkId": self.network_id}

    async def submit_transaction(self, request: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append(request)
        if self.fail is not None:
            raise self.fail
        return {"transactionId": self.reported}


async def test_rpc_provider_submit_refuses_a_node_on_another_network() -> None:
    from kasgate_client.utxo import RpcUtxoProvider

    provider = RpcUtxoProvider(TN10, None)
    wrong = _FakeRpc("mainnet")
    provider._rpc = wrong  # type: ignore[assignment]
    with pytest.raises(sdk.RpcError, match="not on testnet-10"):
        await provider.submit(object())
    assert wrong.submitted == []
    right = _FakeRpc("testnet-10")
    provider._rpc = right  # type: ignore[assignment]
    assert await provider.submit(object()) == "ab" * 32
    assert len(right.submitted) == 1


async def test_rpc_errors_never_carry_a_keyed_rpc_url() -> None:
    from kasgate_client.utxo import RpcUtxoProvider, scrub_rpc_error

    url = "wss://node.example/ws?apikey=SECRET123"
    provider = RpcUtxoProvider(TN10, url)
    failing = _FakeRpc(
        "testnet-10",
        fail=RuntimeError(
            f"connect to {url} failed (see https://other.example/x?token=SECRET123)"
        ),
    )
    provider._rpc = failing  # type: ignore[assignment]
    with pytest.raises(sdk.RpcError) as caught:
        await provider.submit(object())
    assert "SECRET123" not in str(caught.value) and "<rpc-url>" in str(caught.value)
    assert caught.value.__cause__ is None
    assert "SECRET123" not in scrub_rpc_error(Exception(f"x {url}"), url)
    assert len(scrub_rpc_error(Exception("x" * 1_000), url)) == 303


def test_exports() -> None:
    for name in (
        "pay_atomic_two_output",
        "build_atomic_two_output_transaction",
        "validate_atomic_two_output",
        "verify_atomic_layout",
        "broadcast_atomic_two_output",
        "AtomicTwoOutputPayment",
    ):
        assert name in sdk.__all__ and hasattr(sdk, name)
    assert callable(sdk.KasGateClient.pay_atomic_two_output)
