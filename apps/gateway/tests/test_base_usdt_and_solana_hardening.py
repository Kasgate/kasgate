"""Unit tests for the live base:usdt rail and the Solana SPL verifier hardening."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from app.settlement_verifier import (
    BASE_CHAIN_ID,
    BASE_USDT_CONTRACT,
    BASE_USDT_DECIMALS,
    BASE_USDT_RAIL,
    ERC20_TRANSFER_TOPIC0,
    SOLANA_USDT_MINT,
    BaseUsdtVerifier,
    SolanaUsdtVerifier,
    decimal_to_atomic,
)
from app.settlement_verifier.solana_spl import sum_solana_token_deltas
from app.swap.addresses import base58_encode, parse_rail, validate_payout_address
from app.swap.binding import canonical_payout_hash
from app.swap.changenow import RAIL_TICKERS
from app.swap.destination import (
    RAIL_TOKEN_CONTRACTS,
    RAIL_TOKEN_DECIMALS,
    Tn10MockDestinationVerifier,
    build_live_destination_verifier,
    destination_env,
)
from app.swap.mock_provider import MockSwapProvider
from app.swap.types import ACTIVE_RAILS, StablecoinRail

EVM_ADDR = "0x17c84a8830744d0e437ec040b8E0af076e8EABD3"
SOL_ADDR = "AxKYcwfJ2XWBhvhAKWcZ7eLJgaVWxvpYv6rR5V8Mz8Vz"
SOL_SENDER = base58_encode(bytes(range(40, 72)))
SOL_OTHER = base58_encode(bytes(range(80, 112)))
SOL_SIG = base58_encode(bytes(range(1, 65)))


class FakeRpc:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses

    async def call(self, method: str, params: list[Any]) -> Any:
        val = self.responses[method]
        return val(params) if callable(val) else val


# ---- base:usdt rail ---------------------------------------------------------------------------------------------


def test_base_usdt_rail_is_active_with_aliases_and_partner_ticker() -> None:
    assert StablecoinRail.BASE_USDT in ACTIVE_RAILS
    assert parse_rail("base:usdt") is StablecoinRail.BASE_USDT
    assert parse_rail("usdt:base") is StablecoinRail.BASE_USDT
    assert parse_rail(" USDT:Base ") is StablecoinRail.BASE_USDT
    assert RAIL_TICKERS[StablecoinRail.BASE_USDT] == ("usdt", "base")
    assert RAIL_TOKEN_CONTRACTS[StablecoinRail.BASE_USDT] == BASE_USDT_CONTRACT
    assert BASE_USDT_CONTRACT == "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"
    assert RAIL_TOKEN_DECIMALS[StablecoinRail.BASE_USDT] == BASE_USDT_DECIMALS == 6
    assert validate_payout_address(StablecoinRail.BASE_USDT, EVM_ADDR) == EVM_ADDR
    raw = "AB" * 32
    assert canonical_payout_hash(StablecoinRail.BASE_USDT, raw) == "0x" + raw.lower()


def _base_usdt_rpc(amount_atomic: int, *, token: str = BASE_USDT_CONTRACT, chain_id: int = BASE_CHAIN_ID) -> FakeRpc:
    recipient_topic = "0x" + "0" * 24 + EVM_ADDR[2:].lower()
    sender_topic = "0x" + "0" * 24 + "11" * 20
    return FakeRpc(
        {
            "eth_chainId": hex(chain_id),
            "eth_getTransactionReceipt": {
                "transactionHash": "0x" + "ab" * 32,
                "status": "0x1",
                "blockNumber": hex(1000),
                "logs": [
                    {
                        "address": token,
                        "topics": [ERC20_TRANSFER_TOPIC0, sender_topic, recipient_topic],
                        "data": "0x" + f"{amount_atomic:064x}",
                        "removed": False,
                    }
                ],
            },
            "eth_blockNumber": hex(1015),
        }
    )


async def test_base_usdt_verifier_six_decimals() -> None:
    expected = decimal_to_atomic(Decimal("25.50"), decimals=BASE_USDT_DECIMALS, rounding="up")
    assert expected == 25_500_000
    verifier = BaseUsdtVerifier(_base_usdt_rpc(expected))
    assert verifier.rail == BASE_USDT_RAIL
    proof = await verifier.verify_arrival(
        tx_hash="0x" + "ab" * 32, merchant_destination_address=EVM_ADDR, expected_amount_atomic=expected
    )
    assert proof.verified is True and proof.amount_atomic == expected and proof.confirmations == 16
    under = await verifier.verify_arrival(
        tx_hash="0x" + "ab" * 32, merchant_destination_address=EVM_ADDR, expected_amount_atomic=expected + 1
    )
    assert (under.verified, under.failure_reason) == (False, "underpaid")


async def test_base_usdt_verifier_rejects_the_usdc_contract_and_wrong_chain() -> None:
    usdc = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    wrong_token = await BaseUsdtVerifier(_base_usdt_rpc(1_000_000, token=usdc)).verify_arrival(
        tx_hash="0x" + "ab" * 32, merchant_destination_address=EVM_ADDR, expected_amount_atomic=1_000_000
    )
    assert wrong_token.verified is False
    wrong_chain = await BaseUsdtVerifier(_base_usdt_rpc(1_000_000, chain_id=56)).verify_arrival(
        tx_hash="0x" + "ab" * 32, merchant_destination_address=EVM_ADDR, expected_amount_atomic=1_000_000
    )
    assert wrong_chain.verified is False


async def test_base_rpc_configures_both_base_rails_and_mock_settles_base_usdt() -> None:
    live = build_live_destination_verifier(destination_env({"SWAP_DEST_BASE_RPC_URL": "https://base.example/rpc"}))
    try:
        assert live.configured_rails == frozenset({StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT})
    finally:
        await live.aclose()

    async def rate() -> Decimal:
        return Decimal("0.10")

    mock = MockSwapProvider(network="kaspa:testnet-10", rate=rate)
    dest = Tn10MockDestinationVerifier()
    q = await mock.get_fixed_quote(rail=StablecoinRail.BASE_USDT, merchant_payout_usd=Decimal("10.00"))
    order = await mock.create_fixed_order(
        rail=StablecoinRail.BASE_USDT,
        merchant_payout_usd=Decimal("10.00"),
        payout_address=EVM_ADDR,
        refund_address="kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5",
        rate_id=q.rate_id,
    )
    finished = await mock.get_order_status(swap_order_id=order.swap_order_id)
    assert finished.merchant_stablecoin_tx_hash is not None
    assert finished.merchant_stablecoin_tx_hash.startswith("0x")
    check = await dest.check(
        rail=StablecoinRail.BASE_USDT,
        provider="mock",
        tx_hash=canonical_payout_hash(StablecoinRail.BASE_USDT, finished.merchant_stablecoin_tx_hash),
        recipient=EVM_ADDR,
        amount_usd=Decimal("10.00"),
        reported=finished,
    )
    assert check.outcome.value == "verified", check


# ---- Solana SPL hardening ---------------------------------------------------------------------------------------


def _bal(index: int, owner: str | None, amount: int, mint: str = SOLANA_USDT_MINT) -> dict[str, Any]:
    entry: dict[str, Any] = {"accountIndex": index, "mint": mint, "uiTokenAmount": {"amount": str(amount)}}
    if owner is not None:
        entry["owner"] = owner
    return entry


def _sol_tx(
    pre: list[dict[str, Any]], post: list[dict[str, Any]], *, err: Any = None, with_err: bool = True
) -> FakeRpc:
    meta: dict[str, Any] = {"preTokenBalances": pre, "postTokenBalances": post}
    if with_err:
        meta["err"] = err
    return FakeRpc({"getTransaction": {"slot": 1000, "meta": meta}, "getSlot": 1010})


async def _verify(rpc: FakeRpc, expected: int, **kw: Any) -> Any:
    return await SolanaUsdtVerifier(rpc).verify_arrival(
        tx_hash=SOL_SIG, merchant_destination_address=SOL_ADDR, expected_amount_atomic=expected, **kw
    )


async def test_solana_net_delta_sums_all_recipient_accounts() -> None:
    # Two recipient-owned accounts each receive part of the payout: 6 + 6 = 12 >= 10.
    rpc = _sol_tx(
        [_bal(1, SOL_ADDR, 1_000_000)],
        [_bal(1, SOL_ADDR, 7_000_000), _bal(2, SOL_ADDR, 6_000_000)],
    )
    proof = await _verify(rpc, 10_000_000)
    assert proof.verified is True and proof.amount_atomic == 12_000_000


async def test_solana_net_delta_offsets_outflows_between_recipient_accounts() -> None:
    # The recipient moves 5 from account 1 to its own new account 2 and receives nothing: net 0 -> not a payment.
    rpc = _sol_tx([_bal(1, SOL_ADDR, 5_000_000)], [_bal(1, SOL_ADDR, 0), _bal(2, SOL_ADDR, 5_000_000)])
    proof = await _verify(rpc, 1)
    assert (proof.verified, proof.failure_reason) == (False, "underpaid")
    # A closed recipient account (only in pre) counts as an outflow.
    rpc = _sol_tx(
        [_bal(1, SOL_ADDR, 5_000_000), _bal(3, SOL_ADDR, 4_000_000)],
        [_bal(1, SOL_ADDR, 9_000_000)],
    )
    proof = await _verify(rpc, 1)
    assert (proof.verified, proof.amount_atomic, proof.failure_reason) == (False, 0, "underpaid")
    assert sum_solana_token_deltas(
        {"preTokenBalances": [_bal(3, SOL_ADDR, 4)], "postTokenBalances": [_bal(1, SOL_ADDR, 6)]},
        account_keys=[],
        token_mint=SOLANA_USDT_MINT,
        recipient=SOL_ADDR,
    ) == (2, 2)


async def test_solana_ignores_accounts_the_recipient_does_not_own() -> None:
    # accountIndex pointing at the recipient's key is not ownership: only the entry's owner counts.
    meta = {"preTokenBalances": [], "postTokenBalances": [_bal(0, SOL_OTHER, 9_000_000)]}
    assert sum_solana_token_deltas(meta, account_keys=[SOL_ADDR], token_mint=SOLANA_USDT_MINT, recipient=SOL_ADDR) == (
        0,
        0,
    )
    proof = await _verify(_sol_tx([], [_bal(0, SOL_OTHER, 9_000_000), _bal(1, None, 9_000_000)]), 1)
    assert (proof.verified, proof.failure_reason) == (False, "no_matching_transfer")


async def test_solana_missing_err_key_is_malformed() -> None:
    ok = await _verify(_sol_tx([], [_bal(1, SOL_ADDR, 5_000_000)]), 5_000_000)
    assert ok.verified is True
    missing = await _verify(_sol_tx([], [_bal(1, SOL_ADDR, 5_000_000)], with_err=False), 5_000_000)
    assert (missing.verified, missing.failure_reason) == (False, "malformed_reply")
    reverted = await _verify(_sol_tx([], [_bal(1, SOL_ADDR, 5_000_000)], err={"InstructionError": [0, "x"]}), 1)
    assert (reverted.verified, reverted.failure_reason) == (False, "tx_reverted")


async def test_solana_expected_sender_requires_a_source_decrease() -> None:
    pre = [_bal(0, SOL_SENDER, 20_000_000), _bal(1, SOL_ADDR, 0)]
    post = [_bal(0, SOL_SENDER, 10_000_000), _bal(1, SOL_ADDR, 10_000_000)]
    good = await _verify(_sol_tx(pre, post), 10_000_000, expected_sender=SOL_SENDER)
    assert good.verified is True
    # Paid, but not by the expected sender (the named sender's balance did not decrease).
    other_source = [_bal(0, SOL_SENDER, 20_000_000), _bal(2, SOL_OTHER, 20_000_000), _bal(1, SOL_ADDR, 0)]
    other_post = [_bal(0, SOL_SENDER, 20_000_000), _bal(2, SOL_OTHER, 10_000_000), _bal(1, SOL_ADDR, 10_000_000)]
    bad = await _verify(_sol_tx(other_source, other_post), 10_000_000, expected_sender=SOL_SENDER)
    assert (bad.verified, bad.failure_reason) == (False, "no_matching_transfer")
    absent = await _verify(
        _sol_tx([_bal(1, SOL_ADDR, 0)], [_bal(1, SOL_ADDR, 10_000_000)]), 1, expected_sender=SOL_SENDER
    )
    assert (absent.verified, absent.failure_reason) == (False, "no_matching_transfer")


@pytest.mark.parametrize("bad", ["", "not-base58-0OIl", SOL_ADDR[:10], 5, base58_encode(b"\x00" * 32)])
async def test_solana_invalid_expected_sender(bad: Any) -> None:
    proof = await _verify(_sol_tx([], [_bal(1, SOL_ADDR, 5)]), 1, expected_sender=bad)
    assert (proof.verified, proof.failure_reason) == (False, "invalid_expected_sender")
