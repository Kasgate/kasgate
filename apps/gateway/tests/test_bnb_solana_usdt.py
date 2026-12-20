"""Unit tests for live bnb:usdt (BEP-20 USDT) and solana:usdt (SPL USDT) rails."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from app.settlement_verifier import (
    BNB_CHAIN_ID,
    BNB_USDT_CONTRACT,
    BNB_USDT_DECIMALS,
    BNB_USDT_RAIL,
    ERC20_TRANSFER_TOPIC0,
    SOLANA_USDT_DECIMALS,
    SOLANA_USDT_MINT,
    SOLANA_USDT_RAIL,
    BnbUsdtVerifier,
    SolanaUsdtVerifier,
    decimal_to_atomic,
)
from app.swap.addresses import (
    base58_encode,
    parse_rail,
    require_active_rail,
    validate_payout_address,
)
from app.swap.binding import MalformedPayoutHashError, canonical_payout_hash
from app.swap.changenow import RAIL_TICKERS, _rail_for
from app.swap.destination import (
    DestinationOutcome,
    RailDestinationVerifier,
    Tn10MockDestinationVerifier,
    build_live_destination_verifier,
    destination_env,
)
from app.swap.mock_provider import MockSwapProvider
from app.swap.types import (
    ACTIVE_RAILS,
    InvalidPayoutAddressError,
    StablecoinRail,
    UnsupportedRailError,
)

EVM_ADDR = "0x17c84a8830744d0e437ec040b8E0af076e8EABD3"
SOL_ADDR = "AxKYcwfJ2XWBhvhAKWcZ7eLJgaVWxvpYv6rR5V8Mz8Vz"
SOL_SIG = base58_encode(bytes(range(1, 65)))


class FakeRpc:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, list[Any]]] = []

    async def call(self, method: str, params: list[Any]) -> Any:
        self.calls.append((method, params))
        val = self.responses[method]
        return val(params) if callable(val) else val


def test_active_rails_and_aliases() -> None:
    assert StablecoinRail.BASE_USDC in ACTIVE_RAILS
    assert StablecoinRail.BNB_USDT in ACTIVE_RAILS
    assert StablecoinRail.SOLANA_USDT in ACTIVE_RAILS
    assert StablecoinRail.TRON_USDT not in ACTIVE_RAILS

    assert parse_rail("bnb:usdt") is StablecoinRail.BNB_USDT
    assert parse_rail("usdt:bnb") is StablecoinRail.BNB_USDT
    assert parse_rail("solana:usdt") is StablecoinRail.SOLANA_USDT
    assert parse_rail("usdt:solana") is StablecoinRail.SOLANA_USDT
    assert parse_rail("usdc:base") is StablecoinRail.BASE_USDC

    assert require_active_rail(StablecoinRail.BNB_USDT) is StablecoinRail.BNB_USDT
    assert require_active_rail(StablecoinRail.SOLANA_USDT) is StablecoinRail.SOLANA_USDT
    assert parse_rail("base:usdt") is StablecoinRail.BASE_USDT
    assert parse_rail("usdt:base") is StablecoinRail.BASE_USDT
    assert StablecoinRail.BASE_USDT in ACTIVE_RAILS
    with pytest.raises(UnsupportedRailError):
        parse_rail("solana:usdc")


def test_changenow_v2_ticker_mappings() -> None:
    assert RAIL_TICKERS[StablecoinRail.BNB_USDT] == ("usdt", "bsc")
    assert RAIL_TICKERS[StablecoinRail.SOLANA_USDT] == ("usdt", "sol")
    assert _rail_for("usdt", "bsc") is StablecoinRail.BNB_USDT
    assert _rail_for("USDT", "SOL") is StablecoinRail.SOLANA_USDT


def test_bnb_and_solana_address_validation() -> None:
    assert validate_payout_address(StablecoinRail.BNB_USDT, EVM_ADDR) == EVM_ADDR
    for bad_evm in ("0x" + "0" * 40, "0x1234", SOL_ADDR, " " + EVM_ADDR):
        with pytest.raises(InvalidPayoutAddressError):
            validate_payout_address(StablecoinRail.BNB_USDT, bad_evm)

    assert validate_payout_address(StablecoinRail.SOLANA_USDT, SOL_ADDR) == SOL_ADDR
    zero_32 = base58_encode(b"\x00" * 32)
    short_31 = base58_encode(b"\x01" * 31)
    long_33 = base58_encode(b"\x01" * 33)
    for bad_sol in ("", " " + SOL_ADDR, "0OIl" * 10, zero_32, short_31, long_33, EVM_ADDR):
        with pytest.raises(InvalidPayoutAddressError):
            validate_payout_address(StablecoinRail.SOLANA_USDT, bad_sol)


def test_canonical_payout_hash_for_bnb_and_solana() -> None:
    raw_hex = "AB" * 32
    assert canonical_payout_hash(StablecoinRail.BNB_USDT, raw_hex) == "0x" + raw_hex.lower()
    assert canonical_payout_hash(StablecoinRail.BNB_USDT, "0X" + raw_hex) == "0x" + raw_hex.lower()

    assert canonical_payout_hash(StablecoinRail.SOLANA_USDT, SOL_SIG) == SOL_SIG
    zero_64 = base58_encode(b"\x00" * 64)
    short_32 = base58_encode(b"\x02" * 32)
    for bad_sig in ("", " " + SOL_SIG, "0x" + "aa" * 32, zero_64, short_32, "0OIl" * 20):
        with pytest.raises(MalformedPayoutHashError):
            canonical_payout_hash(StablecoinRail.SOLANA_USDT, bad_sig)


async def test_bnb_usdt_verifier_18_decimals() -> None:
    tx_hash = "0x" + "ab" * 32
    expected_atomic = decimal_to_atomic(Decimal("25.50"), decimals=BNB_USDT_DECIMALS, rounding="up")
    assert expected_atomic == 25_500_000_000_000_000_000

    recipient_topic = "0x" + "0" * 24 + EVM_ADDR[2:].lower()
    sender_topic = "0x" + "0" * 24 + "11" * 20
    data_word = "0x" + f"{expected_atomic:064x}"
    rpc = FakeRpc(
        {
            "eth_chainId": hex(BNB_CHAIN_ID),
            "eth_getTransactionReceipt": {
                "transactionHash": tx_hash,
                "status": "0x1",
                "blockNumber": hex(1000),
                "logs": [
                    {
                        "address": BNB_USDT_CONTRACT,
                        "topics": [ERC20_TRANSFER_TOPIC0, sender_topic, recipient_topic],
                        "data": data_word,
                        "removed": False,
                    }
                ],
            },
            "eth_blockNumber": hex(1015),
        }
    )
    verifier = BnbUsdtVerifier(rpc)
    assert verifier.rail == BNB_USDT_RAIL
    proof = await verifier.verify_arrival(
        tx_hash=tx_hash,
        merchant_destination_address=EVM_ADDR,
        expected_amount_atomic=expected_atomic,
        min_confirmations=12,
    )
    assert proof.verified is True
    assert proof.amount_atomic == expected_atomic
    assert proof.confirmations == 16

    # Underpaid check
    under = await verifier.verify_arrival(
        tx_hash=tx_hash,
        merchant_destination_address=EVM_ADDR,
        expected_amount_atomic=expected_atomic + 1,
        min_confirmations=12,
    )
    assert under.verified is False and under.failure_reason == "underpaid"


async def test_solana_usdt_verifier_spl_balance_delta() -> None:
    expected_atomic = decimal_to_atomic(Decimal("12.34"), decimals=SOLANA_USDT_DECIMALS, rounding="up")
    assert expected_atomic == 12_340_000

    rpc = FakeRpc(
        {
            "getTransaction": {
                "slot": 300_000_000,
                "meta": {
                    "err": None,
                    "preTokenBalances": [],  # newly created ATA
                    "postTokenBalances": [
                        {
                            "accountIndex": 2,
                            "mint": SOLANA_USDT_MINT,
                            "owner": SOL_ADDR,
                            "uiTokenAmount": {"amount": str(expected_atomic), "decimals": 6},
                        }
                    ],
                },
                "transaction": {"message": {"accountKeys": ["Sender111", "TokenProgram", "MerchantATA"]}},
            },
            "getSlot": 300_000_005,
        }
    )
    verifier = SolanaUsdtVerifier(rpc)
    assert verifier.rail == SOLANA_USDT_RAIL
    proof = await verifier.verify_arrival(
        tx_hash=SOL_SIG,
        merchant_destination_address=SOL_ADDR,
        expected_amount_atomic=expected_atomic,
        min_confirmations=1,
    )
    assert proof.verified is True
    assert proof.tx_hash == SOL_SIG
    assert proof.amount_atomic == expected_atomic
    assert proof.confirmations == 6
    # Verify exact RPC params
    method, params = rpc.calls[0]
    assert method == "getTransaction"
    assert params == [
        SOL_SIG,
        {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "finalized"},
    ]

    # Reverted tx fails closed
    reverted_rpc = FakeRpc(
        {
            "getTransaction": {"slot": 300_000_000, "meta": {"err": {"InstructionError": [0, "Custom"]}}},
            "getSlot": 300_000_005,
        }
    )
    rev = await SolanaUsdtVerifier(reverted_rpc).verify_arrival(
        tx_hash=SOL_SIG,
        merchant_destination_address=SOL_ADDR,
        expected_amount_atomic=expected_atomic,
    )
    assert rev.verified is False and rev.failure_reason == "tx_reverted"


async def test_destination_env_and_mock_provider_for_bnb_and_solana() -> None:
    env = destination_env(
        {
            "SWAP_DEST_BASE_RPC_URL": "https://base.example/rpc",
            "SWAP_DEST_BSC_RPC_URL": "https://bsc.example/rpc",
            "SWAP_DEST_SOLANA_RPC_URL": "https://sol.example/rpc",
        }
    )
    assert env.bnb_rpc_url == "https://bsc.example/rpc"
    assert env.solana_rpc_url == "https://sol.example/rpc"
    live = build_live_destination_verifier(env)
    try:
        assert {StablecoinRail.BASE_USDC, StablecoinRail.BNB_USDT, StablecoinRail.SOLANA_USDT} <= live.configured_rails
    finally:
        await live.aclose()

    # MockSwapProvider + Tn10MockDestinationVerifier end-to-end for bnb:usdt and solana:usdt
    async def rate() -> Decimal:
        return Decimal("0.10")

    mock = MockSwapProvider(network="kaspa:testnet-10", rate=rate)
    dest = Tn10MockDestinationVerifier()
    for rail, addr in ((StablecoinRail.BNB_USDT, EVM_ADDR), (StablecoinRail.SOLANA_USDT, SOL_ADDR)):
        q = await mock.get_fixed_quote(rail=rail, merchant_payout_usd=Decimal("10.00"))
        order = await mock.create_fixed_order(
            rail=rail,
            merchant_payout_usd=Decimal("10.00"),
            payout_address=addr,
            refund_address="kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5",
            rate_id=q.rate_id,
        )
        finished = await mock.get_order_status(swap_order_id=order.swap_order_id)
        assert finished.merchant_stablecoin_tx_hash is not None
        canonical = canonical_payout_hash(rail, finished.merchant_stablecoin_tx_hash)
        check = await dest.check(
            rail=rail,
            provider="mock",
            tx_hash=canonical,
            recipient=addr,
            amount_usd=Decimal("10.00"),
            reported=finished,
        )
        assert isinstance(dest, RailDestinationVerifier)
        assert check.outcome is DestinationOutcome.VERIFIED, check
