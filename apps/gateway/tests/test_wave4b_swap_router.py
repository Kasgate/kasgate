"""Wave 4B PR-4B-1: non-custodial USDC/USDT swap router and 3-hash KasGate Pay settlement."""

import asyncio
import base64
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from kaspa import PrivateKey
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.chain_guard import scoped_redis_key
from app.config import Settings, get_settings, mainnet_strict_problems
from app.models import PayOrder, StablecoinSettlement, WebhookEvent
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.receipts import (
    ReceiptVerificationError,
    StablecoinSettlementBlock,
    current_key_id,
    sign_receipt,
    sign_stablecoin_settlement_receipt,
    verify_receipt,
)
from app.swap.addresses import (
    base58check_decode,
    parse_rail,
    validate_payout_address,
    validate_refund_address,
)
from app.swap.changelly import ChangellyV2Provider, RsaSha256Signer
from app.swap.changenow import ChangeNowV2Provider
from app.swap.circuit import CircuitBreaker
from app.swap.mock_provider import MockSwapProvider, mock_deposit_address
from app.swap.oracle import (
    GatewayRateOracleFeed,
    OracleBoundsValidator,
    StaticOracleFeed,
    build_quote,
    dispersion_bps,
)
from app.swap.router import StablecoinSettlementRouter, build_router, spread_bps
from app.swap.types import (
    InvalidPayoutAddressError,
    InvalidRefundAddressError,
    OracleQuote,
    ProviderQuote,
    StablecoinRail,
    SwapCircuitOpenError,
    SwapLiquidityBoundsError,
    SwapOracleError,
    SwapOrderResult,
    SwapOrderStatus,
    SwapProviderUnavailableError,
    SwapQuoteError,
    SwapSpreadExceededError,
    UnsupportedRailError,
    protocol_fee_sompi,
)
from app.swap.verifier import NodeBuyerTxVerifier
from tests.conftest import PAYER_ADDRESS, TREASURY, SettingsOverride, bearer, seed_endpoint
from tests.test_wave4a_chain_guard import mainnet

USDC_PAYOUT = "0x" + "a1" * 20
TRON_PAYOUT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
REFUND = PAYER_ADDRESS
RATE = Decimal("0.125")
TXID = "ab" * 32
RECEIPT_KEY = "0b" * 32
PAY_EVENTS = ["pay.kas_confirmed", "pay.stablecoin_settled"]


def _now() -> datetime:
    return datetime.now(UTC)


def _oracle(rate: Decimal = RATE, **kw: Any) -> OracleQuote:
    rates = kw.pop("rates", dict.fromkeys(("coingecko", "coinpaprika", "kraken", "mexc"), rate))
    return build_quote(rates, total_sources=4, observed_at=kw.pop("observed_at", _now()))


class FakeProvider:
    """A scripted provider: swap_input per quote, optional failures, bounds and a call log."""

    def __init__(
        self,
        name: str,
        *,
        swap_input: int = 8_040_201_006,
        min_kas: Decimal = Decimal("1"),
        max_kas: Decimal = Decimal("1000000"),
        deposit: str = "kaspatest:qqh3kvg0fsr9xvdup4um53nphwvz94na039pkzscjtsl6rxj82ng6fmr2urmn",
    ) -> None:
        self.name = name
        self.supported_rails = frozenset(StablecoinRail)
        self.swap_input = swap_input
        self.min_kas = min_kas
        self.max_kas = max_kas
        self.deposit = deposit
        self.fail: Exception | None = None
        self.calls: list[str] = []

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        self.calls.append("quote")
        if self.fail is not None:
            raise self.fail
        return ProviderQuote(
            provider=self.name,
            rail=rail,
            merchant_payout_usd=merchant_payout_usd,
            swap_input_sompi=self.swap_input,
            rate_id=f"{self.name}-rate",
            valid_until=_now() + timedelta(minutes=10),
            min_amount_kas=self.min_kas,
            max_amount_kas=self.max_kas,
        )

    async def create_fixed_order(
        self,
        *,
        rail: StablecoinRail,
        merchant_payout_usd: Decimal,
        payout_address: str,
        refund_address: str,
        rate_id: str,
    ) -> SwapOrderResult:
        self.calls.append("order")
        return SwapOrderResult(
            provider=self.name,
            swap_order_id=f"{self.name}-order",
            rail=rail,
            deposit_address=self.deposit,
            deposit_amount_sompi=self.swap_input,
            expected_payout_amount=merchant_payout_usd,
            payout_address=payout_address,
            refund_address=refund_address,
            rate_id=rate_id,
            valid_until=_now() + timedelta(minutes=10),
            status=SwapOrderStatus.WAITING,
            raw_status="waiting",
        )

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        raise SwapProviderUnavailableError("not used")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _router(
    *providers: FakeProvider, oracle: OracleQuote | None = None, clock: Clock | None = None
) -> StablecoinSettlementRouter:
    return StablecoinSettlementRouter(
        settings=get_settings(),
        providers=list(providers),
        oracle=StaticOracleFeed(oracle or _oracle()),
        breaker=CircuitBreaker(failure_threshold=3, cooldown_seconds=60, clock=clock or Clock()),
    )


# ---------------------------------------------------------------- atomic 2-output math (buyer pays all)


def test_protocol_fee_is_exact_bps_waived_below_the_0_2_kas_minimum() -> None:
    assert protocol_fee_sompi(1_000_000_000, 150, 20_000_000) == 0  # 1.5% of 10 KAS < 0.2 KAS: waived
    assert protocol_fee_sompi(2_000_000_000, 150, 20_000_000) == 30_000_000  # exact
    assert protocol_fee_sompi(2_000_000_001, 150, 20_000_000) == 30_000_001  # ceil(30_000_000.015)
    assert protocol_fee_sompi(10**17 + 1, 150, 20_000_000) == (10**17 * 150 + 150 + 9_999) // 10_000
    with pytest.raises(ValueError):
        protocol_fee_sompi(0, 150, 20_000_000)


async def test_quote_split_is_two_exact_outputs_and_the_merchant_receives_exactly_s(
    override_settings: SettingsOverride,
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    provider = FakeProvider("changenow", swap_input=8_040_201_006)
    quote = await _router(provider).quote(StablecoinRail.BASE_USDC, Decimal("10.00"))
    assert quote.merchant_payout_usd == Decimal("10.00")
    assert quote.swap_input_sompi == 8_040_201_006
    assert quote.protocol_fee_sompi == (8_040_201_006 * 75 + 9_999) // 10_000 == 60_301_508  # Pay default 0.75 %
    assert quote.total_buyer_sompi == quote.swap_input_sompi + quote.protocol_fee_sompi
    assert quote.treasury_address == TREASURY
    assert quote.partner_commission_bps == 0
    assert isinstance(quote.swap_input_sompi, int) and isinstance(quote.protocol_fee_sompi, int)


async def test_mock_provider_reverse_quote_has_no_float_drift() -> None:
    async def rate() -> Decimal:
        return RATE

    mock = MockSwapProvider(network="kaspa:testnet-10", rate=rate, spread_bps=50)
    quote = await mock.get_fixed_quote(rail=StablecoinRail.TRON_USDT, merchant_payout_usd=Decimal("123.45"))
    effective = RATE * Decimal(9_950) / Decimal(10_000)
    expected = int((Decimal("123.45") * 100_000_000 / effective).to_integral_value(rounding=ROUND_CEILING))
    assert quote.swap_input_sompi == expected
    assert quote.partner_commission_bps == 0
    assert mock.deposit_address != TREASURY and mock.deposit_address.startswith("kaspatest:")
    with pytest.raises(SwapProviderUnavailableError):
        MockSwapProvider(network="kaspa:mainnet", rate=rate)


# ---------------------------------------------------------------- rails and addresses


def test_rail_validation() -> None:
    assert parse_rail("base:usdc") is StablecoinRail.BASE_USDC
    assert parse_rail("TRON:USDT") is StablecoinRail.TRON_USDT
    assert parse_rail("bnb:usdt") is StablecoinRail.BNB_USDT
    assert parse_rail("usdt:bnb") is StablecoinRail.BNB_USDT
    assert parse_rail("solana:usdt") is StablecoinRail.SOLANA_USDT
    assert parse_rail("usdt:solana") is StablecoinRail.SOLANA_USDT
    assert parse_rail("base:usdt") is StablecoinRail.BASE_USDT
    assert parse_rail("USDT:BASE") is StablecoinRail.BASE_USDT
    for bad in ("solana:usdc", "kas:kaspa", ""):
        with pytest.raises(UnsupportedRailError):
            parse_rail(bad)


def test_base_usdc_payout_address_is_strict_evm() -> None:
    assert validate_payout_address(StablecoinRail.BASE_USDC, USDC_PAYOUT) == USDC_PAYOUT
    for bad in ("0x" + "0" * 40, "0x" + "a" * 39, "a1" * 21, "0x" + "g" * 40, " " + USDC_PAYOUT, TRON_PAYOUT):
        with pytest.raises(InvalidPayoutAddressError):
            validate_payout_address(StablecoinRail.BASE_USDC, bad)


def test_tron_usdt_payout_address_is_base58check_verified() -> None:
    assert validate_payout_address(StablecoinRail.TRON_USDT, TRON_PAYOUT) == TRON_PAYOUT
    assert base58check_decode(TRON_PAYOUT)[0] == 0x41
    bad_checksum = TRON_PAYOUT[:-1] + ("u" if TRON_PAYOUT[-1] != "u" else "v")
    for bad in (
        bad_checksum,
        "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa",  # Bitcoin (version 0x00), not T...
        "T" + "0" * 33,  # 0 is not Base58
        TRON_PAYOUT[:-1],  # length
        USDC_PAYOUT,
    ):
        with pytest.raises(InvalidPayoutAddressError):
            validate_payout_address(StablecoinRail.TRON_USDT, bad)


def test_refund_address_is_buyer_owned_on_the_active_network() -> None:
    deposit = mock_deposit_address()
    assert (
        validate_refund_address(REFUND, prefix="kaspatest", treasury_address=TREASURY, deposit_address=deposit)
        == REFUND
    )
    mainnet_addr = PrivateKey("03" * 32).to_address("mainnet").to_string()
    flipped = REFUND[:-1] + ("q" if REFUND[-1] != "q" else "p")
    cases = (None, "", "   ", mainnet_addr, TREASURY, TREASURY.upper(), deposit, flipped, "kaspatest:short")
    for bad in cases:
        with pytest.raises(InvalidRefundAddressError):
            validate_refund_address(bad, prefix="kaspatest", treasury_address=TREASURY, deposit_address=deposit)


# ---------------------------------------------------------------- oracle bounds


def test_oracle_bounds_pass_at_the_limits() -> None:
    validator = OracleBoundsValidator(min_sources=3, max_dispersion_bps=100, max_age_seconds=60)
    three = _oracle(rates={"coingecko": Decimal("1.00"), "kraken": Decimal("1.00"), "mexc": Decimal("1.01")})
    assert three.sources_used == 3 and three.total_sources == 4 and three.dispersion_bps == 100
    assert validator.validate(three) is three
    old = _oracle(observed_at=_now() - timedelta(seconds=59.5))
    assert validator.validate(old) is old


def test_oracle_bounds_fail_closed() -> None:
    validator = OracleBoundsValidator(min_sources=3, max_dispersion_bps=100, max_age_seconds=60)
    two = _oracle(rates={"coingecko": RATE, "kraken": RATE})
    wide = _oracle(rates={"coingecko": Decimal("1.00"), "kraken": Decimal("1.00"), "mexc": Decimal("1.0101")})
    assert dispersion_bps([Decimal("1.00"), Decimal("1.00"), Decimal("1.0101")]) == 101
    stale = _oracle(observed_at=_now() - timedelta(seconds=61))
    zero = OracleQuote(
        kas_usd_rate=Decimal(0), sources_used=4, total_sources=4, dispersion_bps=0, observed_at=_now(), source_rates={}
    )
    for quote in (two, wide, stale, zero):
        with pytest.raises(SwapOracleError):
            validator.validate(quote)


async def test_router_fails_closed_before_any_provider_when_the_oracle_is_out_of_bounds() -> None:
    provider = FakeProvider("changenow")
    router = _router(provider, oracle=_oracle(rates={"coingecko": RATE, "kraken": RATE}))
    with pytest.raises(SwapOracleError):
        await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))
    assert provider.calls == []


async def test_gateway_rate_feed_mirrors_four_sources() -> None:
    async def rate() -> Decimal:
        return RATE

    quote = await GatewayRateOracleFeed(rate).snapshot()
    assert (quote.sources_used, quote.total_sources, quote.dispersion_bps, quote.kas_usd_rate) == (4, 4, 0, RATE)

    async def broken() -> Decimal:
        raise RuntimeError("down")

    with pytest.raises(SwapOracleError):
        await GatewayRateOracleFeed(broken).snapshot()


# ---------------------------------------------------------------- spread guard, liquidity, failover, circuit breaker


async def test_spread_guard_passes_at_200_bps_and_trips_the_breaker_above() -> None:
    assert spread_bps(RATE, Decimal(100), 81_632_653_061)[0] == 200
    assert spread_bps(RATE, Decimal(100), 81_632_653_062)[0] == 201
    ok = _router(FakeProvider("changenow", swap_input=81_632_653_061))
    assert (await ok.quote(StablecoinRail.BASE_USDC, Decimal(100))).spread_bps == 200
    provider = FakeProvider("changenow", swap_input=81_632_653_062)
    router = _router(provider)
    with pytest.raises(SwapSpreadExceededError):
        await router.quote(StablecoinRail.BASE_USDC, Decimal(100))
    assert router.breaker.is_open("changenow")
    with pytest.raises(SwapCircuitOpenError):
        await router.quote(StablecoinRail.BASE_USDC, Decimal(100))
    assert provider.calls == ["quote"]


async def test_spread_breach_on_primary_fails_over_to_fallback() -> None:
    primary = FakeProvider("changenow", swap_input=90_000_000_000)
    fallback = FakeProvider("changelly", swap_input=80_400_000_000)
    quote = await _router(primary, fallback).quote(StablecoinRail.BASE_USDC, Decimal(100))
    assert quote.provider == "changelly"


async def test_liquidity_bounds_reject_and_fail_over() -> None:
    below = FakeProvider("changenow", min_kas=Decimal("100"))  # deposit ~80.4 KAS
    with pytest.raises(SwapLiquidityBoundsError):
        await _router(below).quote(StablecoinRail.BASE_USDC, Decimal("10"))
    above = FakeProvider("changenow", max_kas=Decimal("50"))
    with pytest.raises(SwapLiquidityBoundsError):
        await _router(above).quote(StablecoinRail.BASE_USDC, Decimal("10"))
    fallback = FakeProvider("changelly")
    router = _router(FakeProvider("changenow", max_kas=Decimal("50")), fallback)
    assert (await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))).provider == "changelly"
    assert not router.breaker.is_open("changenow")  # out-of-bounds is not a provider fault


async def test_circuit_breaker_trips_routes_to_fallback_fails_closed_and_recovers() -> None:
    clock = Clock()
    primary, fallback = FakeProvider("changenow"), FakeProvider("changelly")
    primary.fail = SwapProviderUnavailableError("HTTP 503")
    router = _router(primary, fallback, clock=clock)
    for _ in range(3):
        assert (await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))).provider == "changelly"
    assert router.breaker.is_open("changenow")
    primary.calls.clear()
    assert (await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))).provider == "changelly"
    assert primary.calls == []  # skipped while open
    fallback.fail = SwapQuoteError("bad")
    for _ in range(3):
        with pytest.raises((SwapQuoteError, SwapCircuitOpenError)):
            await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))
    with pytest.raises(SwapCircuitOpenError):
        await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))
    clock.t += 61
    primary.fail = None
    assert (await router.quote(StablecoinRail.BASE_USDC, Decimal("10"))).provider == "changenow"
    assert not router.breaker.is_open("changenow")


async def test_open_order_refuses_a_refund_address_equal_to_the_deposit_address() -> None:
    provider = FakeProvider("changenow", deposit=REFUND)
    with pytest.raises(InvalidRefundAddressError):
        await _router(provider).open_order(StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND)


# ---------------------------------------------------------------- buyer 2-output verification


class FakeUtxos:
    def __init__(self, by_address: dict[str, list[tuple[str, int]]]) -> None:
        self.by_address = by_address

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return [
            {"outpoint": {"transactionId": tx, "index": i}, "utxoEntry": {"amount": amount}}
            for i, (tx, amount) in enumerate(self.by_address.get(address, []))
        ]


async def test_node_verifier_checks_both_outputs_exactly() -> None:
    deposit = mock_deposit_address()
    kw: dict[str, Any] = {
        "tx_id": TXID,
        "deposit_address": deposit,
        "swap_input_sompi": 1_000,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": 20_000_000,
        "deposit_confirmed_by_provider": False,
        "provider_payin_txid": None,
    }
    await NodeBuyerTxVerifier(FakeUtxos({TREASURY: [(TXID, 20_000_000)], deposit: [(TXID, 1_000)]})).verify(**kw)
    # Deposit already swept by the provider: its confirmation stands in for Output 1 only when bound to this txid.
    await NodeBuyerTxVerifier(FakeUtxos({TREASURY: [(TXID, 20_000_000)]})).verify(
        **{**kw, "deposit_confirmed_by_provider": True, "provider_payin_txid": TXID.upper()}
    )
    cases = {
        "payment_not_found": FakeUtxos({deposit: [(TXID, 1_000)]}),
        "invalid_payment": FakeUtxos({TREASURY: [(TXID, 19_999_999)], deposit: [(TXID, 1_000)]}),
    }
    for code, source in cases.items():
        with pytest.raises(PaymentVerificationError) as caught:
            await NodeBuyerTxVerifier(source).verify(**kw)
        assert caught.value.code == code
    with pytest.raises(PaymentVerificationError) as caught:
        await NodeBuyerTxVerifier(FakeUtxos({TREASURY: [(TXID, 20_000_000)], deposit: [(TXID, 999)]})).verify(**kw)
    assert caught.value.code == "invalid_payment"
    with pytest.raises(PaymentVerificationError) as caught:
        await NodeBuyerTxVerifier(FakeUtxos({TREASURY: [(TXID, 20_000_000)]})).verify(**kw)
    assert caught.value.code == "payment_not_found"


# ---------------------------------------------------------------- ChangeNOW v2 (mocked HTTP)

CN_KEY = "cn-SECRET-key-123"


def _changenow(handler: Callable[[httpx.Request], httpx.Response], key: str = CN_KEY) -> ChangeNowV2Provider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ChangeNowV2Provider(api_key=key, http_client=client)


async def test_changenow_fixed_rate_reverse_quote_order_and_status() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/exchange/estimated-amount"):
            return httpx.Response(
                200,
                json={
                    "fromAmount": 80.40201006,
                    "toAmount": 10,
                    "rateId": "rid-1",
                    "validUntil": "2099-01-01T00:00:00Z",
                },
            )
        if path.endswith("/exchange/range"):
            return httpx.Response(200, json={"minAmount": 5, "maxAmount": 200000})
        if path.endswith("/exchange") and request.method == "POST":
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "id": "cn-order-1",
                    "payinAddress": "kaspa:qdeposit",
                    "payoutAddress": body["address"],
                    "refundAddress": body["refundAddress"],
                    "fromAmount": 80.40201006,
                    "toAmount": 10,
                },
            )
        if path.endswith("/exchange/by-id"):
            return httpx.Response(
                200,
                json={
                    "id": "cn-order-1",
                    "status": "finished",
                    "toCurrency": "usdc",
                    "toNetwork": "base",
                    "payinAddress": "kaspa:qdeposit",
                    "payoutAddress": USDC_PAYOUT,
                    "refundAddress": REFUND,
                    "expectedAmountFrom": 80.40201006,
                    "expectedAmountTo": 10,
                    "payinHash": "cd" * 32,
                    "payoutHash": "0x" + "ef" * 32,
                },
            )
        return httpx.Response(404)

    provider = _changenow(handler)
    quote = await provider.get_fixed_quote(rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("10"))
    assert (quote.swap_input_sompi, quote.rate_id, quote.partner_commission_bps) == (8_040_201_006, "rid-1", 0)
    assert (quote.min_amount_kas, quote.max_amount_kas) == (Decimal(5), Decimal(200000))
    params = dict(seen[0].url.params)
    assert params == {
        "fromCurrency": "kas",
        "toCurrency": "usdc",
        "fromNetwork": "kas",
        "toNetwork": "base",
        "flow": "fixed-rate",
        "type": "reverse",
        "toAmount": "10",
        "useRateId": "true",
    }
    assert all(r.headers["x-changenow-api-key"] == CN_KEY for r in seen)
    order = await provider.create_fixed_order(
        rail=StablecoinRail.BASE_USDC,
        merchant_payout_usd=Decimal("10"),
        payout_address=USDC_PAYOUT,
        refund_address=REFUND,
        rate_id="rid-1",
    )
    body = json.loads(seen[-1].content)
    assert body["flow"] == "fixed-rate" and body["type"] == "reverse" and body["rateId"] == "rid-1"
    assert body["refundAddress"] == REFUND and body["address"] == USDC_PAYOUT and body["toAmount"] == "10"
    assert not any("partner" in key.lower() or "fee" in key.lower() for key in body)  # no partner markup
    assert order.swap_order_id == "cn-order-1" and order.deposit_amount_sompi == 8_040_201_006
    status = await provider.get_order_status(swap_order_id="cn-order-1")
    assert status.status is SwapOrderStatus.FINISHED and status.rail is StablecoinRail.BASE_USDC
    assert status.swap_tx_hash == "cd" * 32 and status.merchant_stablecoin_tx_hash == "0x" + "ef" * 32


async def test_changenow_tron_rail_tickers_and_status_mapping() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/exchange/estimated-amount"):
            assert request.url.params["toCurrency"] == "usdt" and request.url.params["toNetwork"] == "trx"
            return httpx.Response(200, json={"fromAmount": "80", "toAmount": "10", "rateId": "r"})
        if request.url.path.endswith("/exchange/range"):
            return httpx.Response(200, json={"minAmount": 1, "maxAmount": None})
        return httpx.Response(
            200,
            json={
                "id": "o",
                "status": "exchanging",
                "toCurrency": "usdt",
                "toNetwork": "trx",
                "payinAddress": "kaspa:q",
                "payoutAddress": TRON_PAYOUT,
                "expectedAmountFrom": "80",
                "expectedAmountTo": "10",
            },
        )

    provider = _changenow(handler)
    quote = await provider.get_fixed_quote(rail=StablecoinRail.TRON_USDT, merchant_payout_usd=Decimal("10"))
    assert quote.max_amount_kas > Decimal(10**6)
    status = await provider.get_order_status(swap_order_id="o")
    assert status.status is SwapOrderStatus.EXCHANGING and status.rail is StablecoinRail.TRON_USDT


async def test_changenow_errors_never_leak_the_api_key_and_unset_key_refuses() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": f"bad key {request.headers['x-changenow-api-key']}"})

    with pytest.raises(SwapQuoteError) as caught:
        await _changenow(echo).get_fixed_quote(rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("10"))
    assert CN_KEY not in str(caught.value) and "***" in str(caught.value)

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text=CN_KEY)

    with pytest.raises(SwapProviderUnavailableError) as unavailable:
        await _changenow(down).get_fixed_quote(rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("10"))
    assert CN_KEY not in str(unavailable.value)

    def wrong_amount(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"fromAmount": 80, "toAmount": 9.99, "rateId": "r"})

    with pytest.raises(SwapQuoteError):
        await _changenow(wrong_amount).get_fixed_quote(rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("10"))
    with pytest.raises(SwapProviderUnavailableError):
        _changenow(echo, key="  ")
    assert CN_KEY not in repr(_changenow(echo))


# ---------------------------------------------------------------- Changelly v2 (mocked HTTP, injectable signer)

CL_KEY = "cl-SECRET-api-key"


class FakeSigner:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    def sign(self, body: bytes) -> str:
        self.bodies.append(body)
        return "sig-" + str(len(self.bodies))


def _changelly(handler: Callable[[httpx.Request], httpx.Response], signer: Any = None) -> ChangellyV2Provider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ChangellyV2Provider(api_key=CL_KEY, signer=signer or FakeSigner(), http_client=client)


async def test_changelly_fixed_rate_rpc_is_signed_and_maps_status() -> None:
    seen: list[dict[str, Any]] = []
    headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        headers.append(request.headers)
        method = payload["method"]
        if method == "getFixRateForAmount":
            result: Any = [{"id": "rate-9", "amountFrom": "80.5", "amountTo": "10", "minFrom": "2", "maxFrom": "9000"}]
        elif method == "createFixTransaction":
            params = payload["params"]
            result = {
                "id": "cl-1",
                "payinAddress": "kaspa:qcl",
                "payoutAddress": params["address"],
                "refundAddress": params["refundAddress"],
                "amountExpectedFrom": "80.5",
                "amountExpectedTo": "10",
                "status": "new",
            }
        elif method == "getStatus":
            result = "sending"
        else:
            result = [
                {
                    "id": "cl-1",
                    "currencyTo": "usdtrx",
                    "payinAddress": "kaspa:qcl",
                    "payoutAddress": TRON_PAYOUT,
                    "amountExpectedFrom": "80.5",
                    "amountExpectedTo": "10",
                    "payinHash": "aa" * 32,
                    "payoutHash": "bb" * 32,
                }
            ]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    signer = FakeSigner()
    provider = _changelly(handler, signer)
    quote = await provider.get_fixed_quote(rail=StablecoinRail.TRON_USDT, merchant_payout_usd=Decimal("10"))
    assert seen[0]["method"] == "getFixRateForAmount"
    assert seen[0]["params"] == [{"from": "kas", "to": "usdtrx", "amountTo": "10"}]
    assert (quote.swap_input_sompi, quote.rate_id, quote.partner_commission_bps) == (8_050_000_000, "rate-9", 0)
    order = await provider.create_fixed_order(
        rail=StablecoinRail.TRON_USDT,
        merchant_payout_usd=Decimal("10"),
        payout_address=TRON_PAYOUT,
        refund_address=REFUND,
        rate_id="rate-9",
    )
    params = seen[1]["params"]
    assert params == {
        "from": "kas",
        "to": "usdtrx",
        "rateId": "rate-9",
        "address": TRON_PAYOUT,
        "amountTo": "10",
        "refundAddress": REFUND,
    }
    assert order.swap_order_id == "cl-1" and order.status is SwapOrderStatus.WAITING
    status = await provider.get_order_status(swap_order_id="cl-1")
    assert status.status is SwapOrderStatus.SENDING and status.merchant_stablecoin_tx_hash == "bb" * 32
    assert all(h["X-Api-Key"] == CL_KEY for h in headers)
    assert [h["X-Api-Signature"] for h in headers] == [f"sig-{i}" for i in range(1, len(headers) + 1)]
    assert [json.loads(body)["method"] for body in signer.bodies] == [p["method"] for p in seen]


async def test_changelly_rsa_signer_and_redacted_errors() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der_hex = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).hex()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    for secret in (der_hex, pem):
        signature = RsaSha256Signer(secret).sign(b'{"a":1}')
        key.public_key().verify(base64.b64decode(signature), b'{"a":1}', padding.PKCS1v15(), hashes.SHA256())
    assert der_hex not in repr(RsaSha256Signer(der_hex))
    with pytest.raises(SwapProviderUnavailableError):
        RsaSha256Signer("not a key")

    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"message": f"denied for {request.headers['X-Api-Key']}"}})

    with pytest.raises(SwapQuoteError) as caught:
        await _changelly(echo).get_fixed_quote(rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("10"))
    assert CL_KEY not in str(caught.value)
    with pytest.raises(SwapProviderUnavailableError):
        ChangellyV2Provider(api_key="", signer=FakeSigner(), http_client=httpx.AsyncClient())


# ---------------------------------------------------------------- config / mainnet_strict


def test_swap_defaults_tn10_mock_and_mainnet_off() -> None:
    settings = Settings()
    assert settings.swap_active and settings.swap_provider_mode == "mock"
    assert (settings.swap_max_spread_bps, settings.swap_oracle_min_sources) == (200, 3)
    assert (settings.swap_oracle_max_dispersion_bps, settings.swap_oracle_max_age_seconds) == (100, 60)
    assert settings.swap_beta_max_checkout_usd == Decimal("250")
    assert settings.swap_beta_daily_merchant_cap_usd == Decimal("2500")
    assert settings.swap_beta_daily_global_cap_usd == Decimal("10000")
    assert not mainnet().swap_active
    assert mainnet_strict_problems(mainnet()) == []


def test_mainnet_strict_rejects_mock_swap_mode() -> None:
    with pytest.raises(ValidationError, match="SWAP_PROVIDER_MODE=mock is testnet-10 only"):
        mainnet(swap_enabled=True)
    with pytest.raises(ValidationError, match="SWAP_PROVIDER_MODE=mock is testnet-10 only"):
        mainnet(swap_enabled=True, swap_provider_mode="mock", changenow_api_key="k" * 32)
    live = mainnet(swap_enabled=True, swap_provider_mode="live", changenow_api_key="k" * 32)
    assert live.swap_active and mainnet_strict_problems(live) == []
    with pytest.raises(ValidationError, match="SWAP_PROVIDER_MODE=live needs"):
        Settings(swap_provider_mode="live")
    with pytest.raises(ValidationError):
        Settings(swap_beta_max_checkout_usd=Decimal("3000"))


def test_live_router_uses_changenow_then_changelly() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der_hex = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).hex()
    settings = Settings(
        swap_provider_mode="live", changenow_api_key="cn", changelly_api_key="cl", changelly_api_secret=der_hex
    )

    async def rate() -> Decimal:
        return RATE

    router = build_router(settings, http_client=httpx.AsyncClient(), rate=rate)
    assert [p.name for p in router.providers] == ["changenow", "changelly"]
    assert [p.name for p in build_router(Settings(), http_client=httpx.AsyncClient(), rate=rate).providers] == ["mock"]


# ---------------------------------------------------------------- receipts / webhooks: backward compatibility


def _block(**overrides: Any) -> StablecoinSettlementBlock:
    values: dict[str, Any] = {
        "settlement_id": str(uuid.uuid4()),
        "session_id": "pay_" + "1" * 32,
        "rail": "base:usdc",
        "provider": "mock",
        "merchant_payout_usd": "10.000000",
        "merchant_payout_address": USDC_PAYOUT,
        "swap_input_sompi": 8_040_201_006,
        "protocol_fee_sompi": 120_603_016,
        "total_buyer_sompi": 8_160_804_022,
        "buyer_kas_txid": TXID,
        "swap_order_id": "mock_1",
        "swap_tx_hash": "cd" * 32,
        "merchant_stablecoin_tx_hash": "0x" + "ef" * 32,
    }
    values.update(overrides)
    return StablecoinSettlementBlock.model_validate(values)


def test_stablecoin_receipt_v2_is_signed_and_kas_native_receipts_are_unchanged(
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY)
    settings = get_settings()
    key = current_key_id(settings)
    assert key is not None
    receipt = sign_stablecoin_settlement_receipt(settings, _block())
    assert receipt is not None and receipt["scheme"] == "kasgate-receipt-v2" and receipt["txid"] == TXID
    assert receipt["stablecoin_settlement"]["merchant_stablecoin_tx_hash"] == "0x" + "ef" * 32
    assert verify_receipt(receipt, pubkeys=key, network="kaspa:testnet-10") == receipt
    tampered = json.loads(json.dumps(receipt))
    tampered["stablecoin_settlement"]["merchant_payout_address"] = "0x" + "b2" * 20
    with pytest.raises(ReceiptVerificationError):
        verify_receipt(tampered, pubkeys=key, network="kaspa:testnet-10")
    with pytest.raises(ReceiptVerificationError):
        verify_receipt(receipt, pubkeys=key, network="kaspa:mainnet")
    # KAS-native receipts: no stablecoin_settlement key in v1 or v2, and both still verify.
    common = {
        "endpoint_slug": "weather",
        "request_sha256": "1" * 64,
        "response_sha256": "2" * 64,
        "response_status": 200,
        "txid": "3" * 64,
    }
    for version in (1, 2):
        native = sign_receipt(settings, version=version, **common)  # type: ignore[arg-type]
        assert native is not None and "stablecoin_settlement" not in native
        verify_receipt(native, pubkeys=key, network="kaspa:testnet-10")
    v1 = sign_receipt(settings, version=1, **common)
    assert v1 is not None
    smuggled = {**v1, "stablecoin_settlement": receipt["stablecoin_settlement"]}
    with pytest.raises(ReceiptVerificationError):
        verify_receipt(smuggled, pubkeys=key, network="kaspa:testnet-10")
    without_swap_hash = sign_stablecoin_settlement_receipt(settings, _block(swap_tx_hash=None))
    assert without_swap_hash is not None and "swap_tx_hash" not in without_swap_hash["stablecoin_settlement"]
    verify_receipt(without_swap_hash, pubkeys=key, network="kaspa:testnet-10")


def test_no_receipt_without_a_signing_key() -> None:
    assert sign_stablecoin_settlement_receipt(get_settings(), _block()) is None


# ---------------------------------------------------------------- API: end to end (DB, Redis, mock provider)


class FakeVerifier:
    """Records each verification and whether the txid was already locked in Redis when it ran."""

    def __init__(self, redis: Any) -> None:
        self.redis = redis
        self.calls: list[dict[str, Any]] = []
        self.locked_during: list[bool] = []
        self.error: Exception | None = None

    async def verify(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        key = scoped_redis_key("kaspa:testnet-10", "swap", "txid", kwargs["tx_id"])
        self.locked_during.append(bool(await self.redis.exists(key)))
        if self.error is not None:
            raise self.error


_counter = iter(range(16, 250))


async def _merchant(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession]
) -> tuple[uuid.UUID, dict[str, str]]:
    n = next(_counter)
    address = PrivateKey(f"{n:02x}" * 32).to_address("testnet").to_string()
    seed = await seed_endpoint(maker, slug=f"swap-{n}", address=address)
    auth = bearer(seed.api_key)
    hook = await client.post(
        "/v1/webhooks", json={"url": "https://hooks.example.com/pay", "event_types": PAY_EVENTS}, headers=auth
    )
    assert hook.status_code == 201, hook.text
    return seed.merchant_id, auth


async def _order(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, amount: str = "10.00") -> str:
    session_id = "pay_" + uuid.uuid4().hex
    now = _now()
    async with maker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id=session_id,
                merchant_id=merchant_id,
                status="pending",
                reconciliation_status="pending",
                demo=False,
                merchant_authenticated=True,
                settlement_asset="USDC",
                settlement_chain="base",
                rail="usdc:base",
                settlement_address=USDC_PAYOUT,
                deposit_address=USDC_PAYOUT,
                amount_usd=Decimal(amount),
                gross_sompi=10_000_000_000,
                kas_usd_rate=RATE,
                platform_fee_sompi=150_000_000,
                platform_fee_usd=Decimal("0.19"),
                net_settlement_sompi=9_850_000_000,
                net_settlement_usd=Decimal(amount) - Decimal("0.19"),
                receipt_id="rcpt_" + uuid.uuid4().hex,
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
            )
        )
        await db.commit()
    return session_id


def _create_body(session_id: str, **overrides: str) -> dict[str, str]:
    body = {
        "session_id": session_id,
        "settlement_rail": "base:usdc",
        "merchant_payout_address": USDC_PAYOUT,
        "buyer_refund_address": REFUND,
    }
    body.update(overrides)
    return body


async def test_retired_tron_rail_is_refused_for_new_quotes_and_settlements(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(client, sessionmaker)
    quote = await client.post(
        "/v1/pay/stablecoin/quote",
        json={"settlement_rail": "tron:usdt", "merchant_payout_usd": "10.00"},
        headers=auth,
    )
    assert (quote.status_code, quote.json()["error"]) == (422, "unsupported_rail")
    created = await client.post(
        "/v1/pay/stablecoin/settlements",
        json=_create_body(
            await _order(sessionmaker, merchant_id), settlement_rail="tron:usdt", merchant_payout_address=TRON_PAYOUT
        ),
        headers=auth,
    )
    assert (created.status_code, created.json()["error"]) == (422, "unsupported_rail")
    base = await client.post(
        "/v1/pay/stablecoin/quote",
        json={"settlement_rail": "base:usdc", "merchant_payout_usd": "10.00"},
        headers=auth,
    )
    assert base.status_code == 200, base.text


async def test_end_to_end_three_hash_settlement(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY, swap_protocol_fee_bps="75")
    verifier = FakeVerifier(redis)
    app.state.swap_buyer_verifier = verifier
    merchant_id, auth = await _merchant(client, sessionmaker)
    session_id = await _order(sessionmaker, merchant_id, "10.00")

    config = await client.get("/v1/pay/stablecoin/config")
    assert config.json()["rails"] == ["base:usdc", "base:usdt", "bnb:usdt", "solana:usdt"]
    assert config.json()["provider_mode"] == "mock"
    quote = await client.post(
        "/v1/pay/stablecoin/quote", json={"settlement_rail": "base:usdc", "merchant_payout_usd": "10.00"}, headers=auth
    )
    assert quote.status_code == 200, quote.text
    assert quote.json()["fee_bearer"] == "buyer" and quote.json()["oracle_sources_used"] == 4

    created = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=auth)
    assert created.status_code == 201, created.text
    data = created.json()
    x, fee = data["swap_input_sompi"], data["protocol_fee_sompi"]
    assert fee == (x * 75 + 9_999) // 10_000 >= 20_000_000  # exact 0.75 % from 26.67 KAS
    assert data["total_buyer_sompi"] == x + fee
    assert data["merchant_payout_usd"] == "10.000000" and data["status"] == "waiting"
    assert data["outputs"] == [
        {"role": "swap_deposit", "address": mock_deposit_address(), "amount_sompi": x},
        {"role": "protocol_fee", "address": TREASURY, "amount_sompi": fee},
    ]
    assert data["buyer_kas_txid"] is None and data["swap_order_id"].startswith("mock_")
    settlement_id = data["id"]

    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{settlement_id}/payment", json={"buyer_kas_txid": TXID.upper()}, headers=auth
    )
    assert paid.status_code == 200, paid.text
    out = paid.json()
    assert verifier.locked_during == [True]  # locked in Redis BEFORE verification
    assert verifier.calls[0] == {
        "tx_id": TXID,
        "deposit_address": mock_deposit_address(),
        "swap_input_sompi": x,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": fee,
        "deposit_confirmed_by_provider": False,
        "provider_payin_txid": None,
    }
    assert out["status"] == "finished" and out["settled_at"] is not None
    assert out["buyer_kas_txid"] == TXID
    assert out["swap_tx_hash"] == TXID  # the mock reports the bound buyer txid as its payin hash
    assert out["merchant_stablecoin_tx_hash"] == MockSwapProvider.stablecoin_tx_hash(
        StablecoinRail.BASE_USDC, out["swap_order_id"]
    )
    assert out["merchant_stablecoin_tx_hash"].startswith("0x") and len(out["merchant_stablecoin_tx_hash"]) == 66

    # Receipt v2: signed, verifiable, binds all 3 hashes; also served by GET /v1/receipts/{txid}.
    receipt = out["receipt"]
    key = current_key_id(get_settings())
    assert key is not None
    verify_receipt(receipt, pubkeys=key, network="kaspa:testnet-10")
    block = receipt["stablecoin_settlement"]
    assert (block["buyer_kas_txid"], block["swap_order_id"]) == (TXID, out["swap_order_id"])
    assert (block["swap_tx_hash"], block["merchant_stablecoin_tx_hash"]) == (
        out["swap_tx_hash"],
        out["merchant_stablecoin_tx_hash"],
    )
    served = await client.get(f"/v1/receipts/{TXID}")
    assert served.status_code == 200 and served.json()["stablecoin_settlement"] == block
    # The txid locks are permanent once verified.
    assert await redis.ttl(scoped_redis_key("kaspa:testnet-10", "swap", "txid", TXID)) == -1

    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        row = await db.get(StablecoinSettlement, uuid.UUID(settlement_id))
        events = (await db.execute(select(WebhookEvent).where(WebhookEvent.merchant_id == merchant_id))).scalars().all()
    assert (order.status, order.reconciliation_status, order.kas_tx_id) == ("settled", "stablecoin_settled", TXID)
    assert order.settlement_tx_hash == out["merchant_stablecoin_tx_hash"] and order.settlement_mode == "tn10_sandbox"
    assert row is not None and row.receipt_proof == receipt
    by_type = {event.event_type: event.payload for event in events}
    assert set(by_type) == {"pay.kas_confirmed", "pay.stablecoin_settled"}
    settled = by_type["pay.stablecoin_settled"]["data"]["stablecoin_settlement"]
    assert (settled["buyer_kas_txid"], settled["swap_order_id"], settled["swap_tx_hash"]) == (
        TXID,
        out["swap_order_id"],
        out["swap_tx_hash"],
    )
    assert settled["merchant_stablecoin_tx_hash"] == out["merchant_stablecoin_tx_hash"]
    assert by_type["pay.kas_confirmed"]["data"]["stablecoin_settlement"]["buyer_kas_txid"] == TXID

    # Idempotent re-submit; the same txid can never pay another settlement.
    again = await client.post(
        f"/v1/pay/stablecoin/settlements/{settlement_id}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert again.status_code == 200 and again.json()["status"] == "finished"
    other = await client.post(
        "/v1/pay/stablecoin/settlements", json=_create_body(await _order(sessionmaker, merchant_id)), headers=auth
    )
    reuse = await client.post(
        f"/v1/pay/stablecoin/settlements/{other.json()['id']}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert reuse.status_code == 409 and reuse.json()["error"] == "txid_already_used"
    assert len(verifier.calls) == 1


async def test_failed_verification_releases_the_txid_lock(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    verifier = FakeVerifier(redis)
    app.state.swap_buyer_verifier = verifier
    merchant_id, auth = await _merchant(client, sessionmaker)
    created = await client.post(
        "/v1/pay/stablecoin/settlements", json=_create_body(await _order(sessionmaker, merchant_id)), headers=auth
    )
    url = f"/v1/pay/stablecoin/settlements/{created.json()['id']}/payment"
    lock = scoped_redis_key("kaspa:testnet-10", "swap", "txid", "cd" * 32)
    verifier.error = PaymentVerificationError("invalid_payment", "wrong fee output")
    bad = await client.post(url, json={"buyer_kas_txid": "cd" * 32}, headers=auth)
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_payment"
    assert verifier.locked_during == [True] and not await redis.exists(lock)
    verifier.error = RpcUnavailableError("node down")
    down = await client.post(url, json={"buyer_kas_txid": "cd" * 32}, headers=auth)
    assert down.status_code == 503 and not await redis.exists(lock)
    verifier.error = None
    ok = await client.post(url, json={"buyer_kas_txid": "cd" * 32}, headers=auth)
    assert ok.status_code == 200 and ok.json()["status"] == "finished"


async def test_status_sync_walks_the_lifecycle(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any,
    legacy_tron_rail: None,
) -> None:
    async def rate() -> Decimal:
        return RATE

    mock = MockSwapProvider(network="kaspa:testnet-10", rate=rate, steps_to_finish=4)
    app.state.swap_router = StablecoinSettlementRouter(
        settings=get_settings(), providers=[mock], oracle=GatewayRateOracleFeed(rate)
    )
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth = await _merchant(client, sessionmaker)
    created = await client.post(
        "/v1/pay/stablecoin/settlements",
        json=_create_body(
            await _order(sessionmaker, merchant_id), settlement_rail="tron:usdt", merchant_payout_address=TRON_PAYOUT
        ),
        headers=auth,
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    sync = f"/v1/pay/stablecoin/settlements/{sid}/sync"
    waiting = await client.post(sync, headers=auth)
    assert waiting.json()["status"] == "waiting"  # never polled before the buyer pays
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "ee" * 32}, headers=auth
    )
    # The pre-verification poll is read-only: the payment's own sync is the first lifecycle step.
    assert paid.json()["status"] == "confirming" and paid.json()["merchant_stablecoin_tx_hash"] is None
    exchanging = await client.post(sync, headers=auth)
    assert exchanging.json()["status"] == "exchanging"
    sending = await client.post(sync, headers=auth)
    assert sending.json()["status"] == "sending" and sending.json()["swap_tx_hash"] is not None
    finished = await client.post(sync, headers=auth)
    body = finished.json()
    assert body["status"] == "finished" and len(body["merchant_stablecoin_tx_hash"]) == 64  # TRC20 hash format
    assert body["receipt"] is None  # no RECEIPT_SIGNING_KEY configured
    read = await client.get(f"/v1/pay/stablecoin/settlements/{sid}", headers=auth)
    assert read.json() == body


async def test_create_validates_rail_addresses_order_and_merchant(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(client, sessionmaker)
    _, other_auth = await _merchant(client, sessionmaker)
    session_id = await _order(sessionmaker, merchant_id)
    cases = [
        (_create_body(session_id, settlement_rail="solana:usdc"), 422, None),
        (_create_body(session_id, merchant_payout_address="0x" + "0" * 40), 422, "invalid_payout_address"),
        (_create_body(session_id, settlement_rail="tron:usdt"), 422, "unsupported_rail"),
        (_create_body(session_id, buyer_refund_address=TREASURY), 422, "invalid_refund_address"),
        (_create_body(session_id, buyer_refund_address=mock_deposit_address()), 422, "invalid_refund_address"),
        (_create_body("pay_" + "f" * 32), 404, "order_not_found"),
    ]
    for body, status, code in cases:
        response = await client.post("/v1/pay/stablecoin/settlements", json=body, headers=auth)
        assert response.status_code == status, (body, response.text)
        if code is not None:
            assert response.json()["error"] == code
    foreign = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=other_auth)
    assert foreign.status_code == 404
    unauth = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id))
    assert unauth.status_code == 401
    first = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=auth)
    assert first.status_code == 201
    dup = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=auth)
    assert dup.status_code == 409 and dup.json()["error"] == "settlement_exists"
    missing = await client.get(f"/v1/pay/stablecoin/settlements/{first.json()['id']}", headers=other_auth)
    assert missing.status_code == 404


async def test_expired_quote_is_refused_and_released(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth = await _merchant(client, sessionmaker)
    created = await client.post(
        "/v1/pay/stablecoin/settlements", json=_create_body(await _order(sessionmaker, merchant_id)), headers=auth
    )
    sid = created.json()["id"]
    async with sessionmaker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.id == uuid.UUID(sid))
            # Past the 5-minute deposit grace window shared by manual txid submission and automatic detection.
            .values(quote_expires_at=_now() - timedelta(seconds=301))
        )
        await db.commit()
    late = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "12" * 32}, headers=auth
    )
    assert late.status_code == 409 and late.json()["error"] == "quote_expired"
    assert not await redis.exists(scoped_redis_key("kaspa:testnet-10", "swap", "txid", "12" * 32))
    read = await client.get(f"/v1/pay/stablecoin/settlements/{sid}", headers=auth)
    assert read.json()["status"] == "expired"


# ---------------------------------------------------------------- Beta volume caps (DB-backed, atomic)


async def test_single_checkout_cap(client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    merchant_id, auth = await _merchant(client, sessionmaker)
    over = await client.post(
        "/v1/pay/stablecoin/settlements",
        json=_create_body(await _order(sessionmaker, merchant_id, "250.01")),
        headers=auth,
    )
    assert over.status_code == 422 and over.json()["error"] == "swap_cap_exceeded"
    quote = await client.post(
        "/v1/pay/stablecoin/quote", json={"settlement_rail": "base:usdc", "merchant_payout_usd": "250.01"}, headers=auth
    )
    assert quote.status_code == 422
    at_cap = await client.post(
        "/v1/pay/stablecoin/settlements",
        json=_create_body(await _order(sessionmaker, merchant_id, "250.00")),
        headers=auth,
    )
    assert at_cap.status_code == 201, at_cap.text


async def test_daily_merchant_and_global_caps_exclude_released_settlements(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    async with sessionmaker() as db:
        await db.execute(StablecoinSettlement.__table__.delete())
        await db.commit()
    override_settings(
        swap_beta_max_checkout_usd="250", swap_beta_daily_merchant_cap_usd="500", swap_beta_daily_global_cap_usd="600"
    )
    a, auth_a = await _merchant(client, sessionmaker)
    b, auth_b = await _merchant(client, sessionmaker)
    c, auth_c = await _merchant(client, sessionmaker)

    async def create(merchant: uuid.UUID, auth: dict[str, str], amount: str) -> httpx.Response:
        body = _create_body(await _order(sessionmaker, merchant, amount))
        return await client.post("/v1/pay/stablecoin/settlements", json=body, headers=auth)

    first = await create(a, auth_a, "250.00")
    assert first.status_code == 201
    assert (await create(a, auth_a, "250.00")).status_code == 201
    blocked = await create(a, auth_a, "0.01")
    assert blocked.status_code == 422 and "merchant" in blocked.json()["message"]
    assert (await create(b, auth_b, "100.00")).status_code == 201
    global_block = await create(c, auth_c, "0.01")
    assert global_block.status_code == 422 and "global" in global_block.json()["message"]

    # Failed / refunded settlements and unpaid expired quotes release their volume.
    async with sessionmaker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.id == uuid.UUID(first.json()["id"]))
            .values(status="failed")
        )
        await db.commit()
    assert (await create(c, auth_c, "200.00")).status_code == 201
    async with sessionmaker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.merchant_id == c)
            .values(quote_expires_at=_now() - timedelta(seconds=1))
        )
        await db.commit()
    assert (await create(c, auth_c, "250.00")).status_code == 201


async def test_concurrent_checkouts_cannot_exceed_the_merchant_cap(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    async with sessionmaker() as db:
        await db.execute(StablecoinSettlement.__table__.delete())
        await db.commit()
    override_settings(swap_beta_daily_merchant_cap_usd="500")
    merchant_id, auth = await _merchant(client, sessionmaker)
    bodies = [_create_body(await _order(sessionmaker, merchant_id, "250.00")) for _ in range(5)]
    responses = await asyncio.gather(
        *(client.post("/v1/pay/stablecoin/settlements", json=body, headers=auth) for body in bodies)
    )
    assert sorted(r.status_code for r in responses) == [201, 201, 422, 422, 422]


async def test_swap_disabled_answers_404(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    override_settings(swap_enabled="false")
    merchant_id, auth = await _merchant(client, sessionmaker)
    response = await client.post(
        "/v1/pay/stablecoin/settlements", json=_create_body(await _order(sessionmaker, merchant_id)), headers=auth
    )
    assert response.status_code == 404 and response.json()["error"] == "stablecoin_settlement_disabled"


# ---------------------------------------------------------------- 01 review fixes (M1, M2, L1, L3)


async def _rate() -> Decimal:
    return RATE


def _mock_router(app: FastAPI, **kw: Any) -> MockSwapProvider:
    mock = MockSwapProvider(network="kaspa:testnet-10", rate=_rate, **kw)
    app.state.swap_router = StablecoinSettlementRouter(
        settings=get_settings(), providers=[mock], oracle=GatewayRateOracleFeed(_rate)
    )
    return mock


async def _created(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession]
) -> tuple[uuid.UUID, dict[str, str], str, dict[str, Any]]:
    merchant_id, auth = await _merchant(client, maker)
    session_id = await _order(maker, merchant_id)
    created = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=auth)
    assert created.status_code == 201, created.text
    data: dict[str, Any] = created.json()
    return merchant_id, auth, session_id, data


def _node_verifier(app: FastAPI, data: dict[str, Any], txid: str, *, deposit_visible: bool) -> None:
    utxos: dict[str, list[tuple[str, int]]] = {TREASURY: [(txid, data["protocol_fee_sompi"])]}
    if deposit_visible:
        utxos[data["swap_deposit_address"]] = [(txid, data["swap_input_sompi"])]
    app.state.swap_buyer_verifier = NodeBuyerTxVerifier(FakeUtxos(utxos))


async def test_m1_node_verifier_binds_the_swept_deposit_fallback_to_the_payin_hash() -> None:
    deposit = mock_deposit_address()
    swept = NodeBuyerTxVerifier(FakeUtxos({TREASURY: [(TXID, 20_000_000)]}))
    kw: dict[str, Any] = {
        "tx_id": TXID,
        "deposit_address": deposit,
        "swap_input_sompi": 1_000,
        "treasury_address": TREASURY,
        "protocol_fee_sompi": 20_000_000,
        "deposit_confirmed_by_provider": True,
    }
    for payin in (None, "", "cd" * 32, "0x" + "cd" * 32):
        with pytest.raises(PaymentVerificationError) as caught:
            await swept.verify(**kw, provider_payin_txid=payin)
        assert caught.value.code == ("payment_not_found" if not payin else "invalid_payment"), payin
    await swept.verify(**kw, provider_payin_txid="0x" + TXID.upper())
    # Not confirmed by the provider: a matching payin hash alone is not enough either.
    with pytest.raises(PaymentVerificationError) as caught:
        await swept.verify(**{**kw, "deposit_confirmed_by_provider": False}, provider_payin_txid=TXID)
    assert caught.value.code == "payment_not_found"


@pytest.mark.parametrize("provider_finished", [False, True])
async def test_m1_fee_only_txid_with_a_mismatched_provider_payin_hash_is_rejected(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    provider_finished: bool,
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    mock = _mock_router(app, steps_to_finish=1 if provider_finished else 3)
    merchant_id, auth, _, data = await _created(client, sessionmaker)
    sid, order_id = data["id"], data["swap_order_id"]
    fee_only = "f1" * 32
    if provider_finished:
        # Someone else's deposit was swept and the order is finished; the submitted txid only paid the treasury fee.
        mock._polls[order_id] = 1
    else:
        mock._polls[order_id] = 1  # confirming
    mock.override_payin_hash(order_id, "d0" * 32)
    _node_verifier(app, data, fee_only, deposit_visible=False)
    response = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": fee_only}, headers=auth
    )
    assert response.status_code == 422 and response.json()["error"] == "invalid_payment", response.text
    for key in (
        scoped_redis_key("kaspa:testnet-10", "swap", "txid", fee_only),
        f"kasgate:pay:txid:{fee_only}",
    ):
        assert not await redis.exists(key)
    async with sessionmaker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(sid))
    assert row is not None and row.buyer_kas_txid is None and row.status in ("waiting", "created")
    assert merchant_id


async def test_m1_fee_only_txid_is_rejected_when_the_provider_reports_no_payin_hash(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    mock = _mock_router(app, steps_to_finish=3)
    _, auth, _, data = await _created(client, sessionmaker)
    mock._polls[data["swap_order_id"]] = 1
    mock.override_payin_hash(data["swap_order_id"], None)
    fee_only = "f2" * 32
    _node_verifier(app, data, fee_only, deposit_visible=False)
    response = await client.post(
        f"/v1/pay/stablecoin/settlements/{data['id']}/payment", json={"buyer_kas_txid": fee_only}, headers=auth
    )
    assert response.status_code == 409 and response.json()["error"] == "payment_not_found", response.text


async def test_m1_matching_payin_hash_with_a_spent_deposit_utxo_passes(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY, swap_protocol_fee_bps="75")
    mock = _mock_router(app, steps_to_finish=2)
    _, auth, session_id, data = await _created(client, sessionmaker)
    # The provider already saw and swept the buyer's deposit (confirming) and reports it as its payinHash.
    mock._polls[data["swap_order_id"]] = 1
    txid = "b2" * 32
    _node_verifier(app, data, txid, deposit_visible=False)
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{data['id']}/payment", json={"buyer_kas_txid": txid}, headers=auth
    )
    assert paid.status_code == 200, paid.text
    out = paid.json()
    assert out["buyer_kas_txid"] == txid and out["status"] == "finished"
    assert out["swap_tx_hash"] == txid and out["receipt"]["stablecoin_settlement"]["swap_tx_hash"] == txid
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
    assert (order.status, order.reconciliation_status) == ("settled", "stablecoin_settled")


async def test_m1_pre_verification_poll_never_advances_the_mock_lifecycle(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    mock = _mock_router(app, steps_to_finish=1)  # one advancing poll would reach FINISHED
    _, auth, _, data = await _created(client, sessionmaker)
    order_id = data["swap_order_id"]
    verifier = FakeVerifier(redis)
    verifier.error = PaymentVerificationError("payment_not_found", "not yet")
    app.state.swap_buyer_verifier = verifier
    url = f"/v1/pay/stablecoin/settlements/{data['id']}/payment"
    for _ in range(3):
        retry = await client.post(url, json={"buyer_kas_txid": TXID}, headers=auth)
        assert retry.status_code == 409 and retry.json()["error"] == "payment_not_found"
    assert mock.polls(order_id) == 0
    assert [call["deposit_confirmed_by_provider"] for call in verifier.calls] == [False, False, False]
    assert (await mock.peek_order_status(swap_order_id=order_id)).status is SwapOrderStatus.WAITING
    verifier.error = None
    paid = await client.post(url, json={"buyer_kas_txid": TXID}, headers=auth)
    assert paid.status_code == 200 and paid.json()["status"] == "finished"
    assert mock.polls(order_id) == 1  # only the post-verification sync advanced it


async def test_m2_persist_order_never_overwrites_a_stablecoin_settled_order(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    from app.pay_checkout import PaySession, session_key
    from app.pay_orders import persist_order

    override_settings(receipt_signing_key=RECEIPT_KEY)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth, session_id, data = await _created(client, sessionmaker)
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{data['id']}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert paid.json()["status"] == "finished"
    async with sessionmaker() as db:
        before = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        snapshot = (before.status, before.reconciliation_status, before.kas_tx_id, before.settlement_tx_hash)
    assert snapshot[:3] == ("settled", "stablecoin_settled", TXID)

    # A direct-KAS checkout write of the same session (settle-time, strict) built from a stale pending session.
    created = await client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": str(merchant_id),
            "item_name": "Sticker",
            "amount_usd": "10.00",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": REFUND,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    raw = await redis.get(session_key(created.json()["session_id"]))
    stale = PaySession.model_validate_json(raw).model_copy(
        update={
            "session_id": session_id,
            "status": "settled",
            "reconciliation_status": "reconciled",
            "kas_tx_id": "ee" * 32,
            "settlement_tx_hash": "ee" * 32,
        }
    )
    await persist_order(sessionmaker, stale, ["pay.kas_confirmed", "pay.reconciled"], strict=True)
    async with sessionmaker() as db:
        after = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        events = (await db.execute(select(WebhookEvent).where(WebhookEvent.merchant_id == merchant_id))).scalars().all()
    assert (after.status, after.reconciliation_status, after.kas_tx_id, after.settlement_tx_hash) == snapshot
    assert "pay.reconciled" not in {event.event_type for event in events}


async def test_m2_binding_a_stablecoin_payment_closes_the_direct_kas_checkout_session(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    from app.pay_checkout import session_key, session_settled_key

    mock = _mock_router(app, steps_to_finish=4)
    merchant_id, auth = await _merchant(client, sessionmaker)
    created = await client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": str(merchant_id),
            "item_name": "Sticker",
            "amount_usd": "10.00",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": REFUND,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    settlement = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_id), headers=auth)
    assert settlement.status_code == 201, settlement.text
    sid = settlement.json()["id"]
    assert not await redis.exists(session_settled_key(session_id))  # creating alone leaves checkout open
    verifier = FakeVerifier(redis)
    app.state.swap_buyer_verifier = verifier
    verifier.error = PaymentVerificationError("invalid_payment", "bad")
    bad = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "aa" * 32}, headers=auth
    )
    assert bad.status_code == 422 and not await redis.exists(session_settled_key(session_id))
    verifier.error = None
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert paid.status_code == 200, paid.text
    guard = await redis.get(session_settled_key(session_id))
    assert (guard.decode() if isinstance(guard, bytes) else guard) == f"swap:{sid}"
    stored = json.loads(await redis.get(session_key(session_id)))
    assert (stored["status"], stored["reconciliation_status"]) == ("settled", "stablecoin_settled")
    confirm = await client.post(f"/v1/pay/sessions/{session_id}/confirm", json={"txid": "ac" * 32})
    assert confirm.status_code == 409 and confirm.json()["error"] == "session_already_settled", confirm.text
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
    assert order.status == "pending" and mock.polls(settlement.json()["swap_order_id"]) == 1


async def test_m2_sync_does_not_finish_when_the_order_was_already_settled(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY)
    _mock_router(app, steps_to_finish=3)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth, session_id, data = await _created(client, sessionmaker)
    sid = data["id"]
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert paid.json()["status"] == "confirming"
    # The direct-KAS checkout settled the order in the meantime.
    async with sessionmaker() as db:
        await db.execute(
            update(PayOrder)
            .where(PayOrder.session_id == session_id)
            .values(status="settled", reconciliation_status="reconciled", kas_tx_id="cc" * 32)
        )
        await db.commit()
    sync = f"/v1/pay/stablecoin/settlements/{sid}/sync"
    await client.post(sync, headers=auth)
    done = await client.post(sync, headers=auth)
    body = done.json()
    assert done.status_code == 200, done.text
    assert body["status"] == "failed" and body["error_code"] == "order_already_settled"
    assert body["settled_at"] is None and body["receipt"] is None
    again = await client.post(sync, headers=auth)
    assert again.json()["status"] == "failed" and again.json()["error_code"] == "order_already_settled"
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        events = (await db.execute(select(WebhookEvent).where(WebhookEvent.merchant_id == merchant_id))).scalars().all()
    assert (order.status, order.reconciliation_status, order.kas_tx_id) == ("settled", "reconciled", "cc" * 32)
    assert "pay.stablecoin_settled" not in {event.event_type for event in events}
    assert not await redis.exists(f"kasgate:receipt:{TXID}")


async def test_l1_second_txid_lock_is_released_when_the_settlement_is_already_paid(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    from app.pay_checkout import txid_lock_key
    from app.proxy import lock_key as shared_tx_lock_key

    _mock_router(app, steps_to_finish=4)
    _, auth, _, data = await _created(client, sessionmaker)
    sid = data["id"]
    first, second = "a1" * 32, "a2" * 32

    class RacingVerifier(FakeVerifier):
        async def verify(self, **kwargs: Any) -> None:
            await super().verify(**kwargs)
            if kwargs["tx_id"] == second:
                # A concurrent submission binds the first txid while this one is being verified.
                async with sessionmaker() as db:
                    await db.execute(
                        update(StablecoinSettlement)
                        .where(StablecoinSettlement.id == uuid.UUID(sid))
                        .values(buyer_kas_txid=first, status="confirming")
                    )
                    await db.commit()

    app.state.swap_buyer_verifier = RacingVerifier(redis)
    response = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": second}, headers=auth
    )
    assert response.status_code == 409 and response.json()["error"] == "settlement_already_paid", response.text
    for key in (
        scoped_redis_key("kaspa:testnet-10", "swap", "txid", second),
        txid_lock_key(second),
        shared_tx_lock_key(second),
    ):
        assert not await redis.exists(key), key
    async with sessionmaker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(sid))
    assert row is not None and row.buyer_kas_txid == first


async def test_l3_open_order_rejects_a_bad_provider_deposit_address() -> None:
    treasury = get_settings().kasgate_treasury_address
    kaspatest_deposit = mock_deposit_address()
    mainnet_deposit = PrivateKey("0e" * 32).to_address("mainnet").to_string()
    bad_checksum = kaspatest_deposit[:-1] + ("q" if kaspatest_deposit[-1] != "q" else "p")
    for deposit in ("not-an-address", mainnet_deposit, bad_checksum, treasury, treasury.upper()):
        provider = FakeProvider("changenow", deposit=deposit)
        with pytest.raises(SwapQuoteError):
            await _router(provider).open_order(StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND)
        assert provider.calls == ["quote", "order"]
    # Failover: a primary returning the treasury is skipped, the fallback's valid deposit is used.
    primary = FakeProvider("changenow", deposit=treasury)
    fallback = FakeProvider("changelly")
    _, order = await _router(primary, fallback).open_order(StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND)
    assert order.provider == "changelly" and order.deposit_address == mock_deposit_address()


# ---------------------------------------------------------------- 05 QA round 1 fixes (M1, M2, L1, L2, L4)


class TamperedMock(MockSwapProvider):
    """A mock whose STATUS replies are altered (05's attack): the stored settlement is what KasGate trusts."""

    tamper: dict[str, Any]

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        result = await super().get_order_status(swap_order_id=swap_order_id)
        return result.model_copy(update=self.tamper)


async def _events_of(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> list[str]:
    async with maker() as db:
        rows = (await db.execute(select(WebhookEvent).where(WebhookEvent.merchant_id == merchant_id))).scalars().all()
    return [event.event_type for event in rows]


def _swap_locks(txid: str) -> list[str]:
    from app.pay_routes import _lock_keys

    return _lock_keys(get_settings(), txid)


async def _locks_held(redis: Any, txid: str) -> list[bool]:
    return [bool(await redis.exists(key)) for key in _swap_locks(txid)]


def _settlement_row(**overrides: Any) -> StablecoinSettlement:
    fields: dict[str, Any] = {
        "rail": "base:usdc",
        "merchant_payout_address": USDC_PAYOUT,
        "merchant_payout_usd": Decimal("10"),
        "swap_deposit_address": mock_deposit_address(),
        "swap_input_sompi": 8_000_000_000,
        "buyer_kas_txid": TXID,
    }
    fields.update(overrides)
    return StablecoinSettlement(**fields)


def _reply(**overrides: Any) -> SwapOrderResult:
    fields: dict[str, Any] = {
        "provider": "mock",
        "swap_order_id": "mock_x",
        "rail": StablecoinRail.BASE_USDC,
        "deposit_address": mock_deposit_address(),
        "deposit_amount_sompi": 8_000_000_000,
        "expected_payout_amount": Decimal("10"),
        "payout_address": USDC_PAYOUT,
        "refund_address": REFUND,
        "rate_id": "r",
        "valid_until": _now() + timedelta(minutes=5),
        "status": SwapOrderStatus.CONFIRMING,
        "raw_status": "confirming",
    }
    fields.update(overrides)
    return SwapOrderResult(**fields)


def test_m1_provider_reply_binding_rules() -> None:
    from app.swap.binding import provider_reply_mismatch

    row = _settlement_row()
    assert provider_reply_mismatch(row, _reply()) is None
    # EVM payout addresses compare case-insensitively, a larger deposit / payout never short-pays the merchant.
    assert provider_reply_mismatch(row, _reply(payout_address=USDC_PAYOUT.upper().replace("0X", "0x"))) is None
    assert provider_reply_mismatch(row, _reply(deposit_amount_sompi=9_000_000_000)) is None
    assert provider_reply_mismatch(row, _reply(expected_payout_amount=Decimal("10.5"))) is None
    assert provider_reply_mismatch(row, _reply(deposit_address=mock_deposit_address().upper())) is None
    assert provider_reply_mismatch(row, _reply(swap_tx_hash="0x" + TXID.upper())) is None
    assert provider_reply_mismatch(row, _reply(swap_tx_hash=None)) is None
    assert provider_reply_mismatch(_settlement_row(buyer_kas_txid=None), _reply(swap_tx_hash="dd" * 32)) is None
    for bad in (
        {"rail": StablecoinRail.TRON_USDT},
        {"payout_address": "0x" + "ee" * 20},
        {"expected_payout_amount": Decimal("5")},
        {"deposit_address": REFUND},
        {"deposit_amount_sompi": 1},
        {"swap_tx_hash": "dd" * 32},
    ):
        assert provider_reply_mismatch(row, _reply(**bad)) is not None, bad
    # Tron Base58Check addresses are case-sensitive.
    tron = _settlement_row(rail="tron:usdt", merchant_payout_address=TRON_PAYOUT)
    assert provider_reply_mismatch(tron, _reply(rail=StablecoinRail.TRON_USDT, payout_address=TRON_PAYOUT)) is None
    assert (
        provider_reply_mismatch(tron, _reply(rail=StablecoinRail.TRON_USDT, payout_address=TRON_PAYOUT.lower()))
        is not None
    )


@pytest.mark.parametrize(
    "tamper",
    [
        {"payout_address": "0x" + "ee" * 20},
        {"deposit_amount_sompi": 1},
        {"expected_payout_amount": Decimal("5.00")},
        {"deposit_address": REFUND},
        {"swap_tx_hash": "dd" * 32},
    ],
)
async def test_m1_tampered_provider_status_reply_fails_closed(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    tamper: dict[str, Any],
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY)
    mock = TamperedMock(network="kaspa:testnet-10", rate=_rate, steps_to_finish=1)
    app.state.swap_router = StablecoinSettlementRouter(
        settings=get_settings(), providers=[mock], oracle=GatewayRateOracleFeed(_rate)
    )
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth, session_id, data = await _created(client, sessionmaker)
    mock.tamper = tamper  # the reply is altered AFTER the order was opened and verified
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{data['id']}/payment", json={"buyer_kas_txid": TXID}, headers=auth
    )
    assert paid.status_code == 200, paid.text
    out = paid.json()
    assert out["status"] == "failed" and out["error_code"] == "provider_status_mismatch", out
    assert out["settled_at"] is None and out["receipt"] is None and out["merchant_stablecoin_tx_hash"] is None
    async with sessionmaker() as db:
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
        row = await db.get(StablecoinSettlement, uuid.UUID(data["id"]))
    assert (order.status, order.reconciliation_status, order.kas_tx_id) == ("pending", "pending", None)
    assert row is not None and row.receipt_proof is None and row.merchant_stablecoin_tx_hash is None
    assert "pay.stablecoin_settled" not in await _events_of(sessionmaker, merchant_id)
    assert not await redis.exists(f"kasgate:receipt:{TXID}")
    # A failed settlement stays failed on every later sync.
    again = await client.post(f"/v1/pay/stablecoin/settlements/{data['id']}/sync", headers=auth)
    assert again.json()["status"] == "failed" and again.json()["error_code"] == "provider_status_mismatch"


@pytest.mark.parametrize("second_hash", ["0x" + "77" * 32, "0x" + "AB" * 32])
async def test_m2_a_payout_hash_can_settle_only_one_order(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    second_hash: str,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY)
    mock = _mock_router(app, steps_to_finish=1)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth, _, first = await _created(client, sessionmaker)
    first_hash = "0x" + ("77" if second_hash == "0x" + "77" * 32 else "ab") * 32
    mock.override_payout_hash(first["swap_order_id"], first_hash.upper().replace("0X", "0x"))  # mixed case on purpose
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{first['id']}/payment", json={"buyer_kas_txid": "a7" * 32}, headers=auth
    )
    assert paid.json()["status"] == "finished"
    assert paid.json()["merchant_stablecoin_tx_hash"] == first_hash  # stored lower-case

    session_two = await _order(sessionmaker, merchant_id)
    created = await client.post("/v1/pay/stablecoin/settlements", json=_create_body(session_two), headers=auth)
    assert created.status_code == 201, created.text
    second = created.json()
    mock.override_payout_hash(second["swap_order_id"], second_hash)
    other_txid = "a8" * 32
    dup = await client.post(
        f"/v1/pay/stablecoin/settlements/{second['id']}/payment", json={"buyer_kas_txid": other_txid}, headers=auth
    )
    assert dup.status_code == 200, dup.text
    body = dup.json()
    assert body["status"] == "failed" and body["error_code"] == "duplicate_payout_tx_hash", body
    assert body["merchant_stablecoin_tx_hash"] is None and body["receipt"] is None and body["settled_at"] is None
    async with sessionmaker() as db:
        order_two = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_two))).scalar_one()
        first_row = await db.get(StablecoinSettlement, uuid.UUID(first["id"]))
    assert (order_two.status, order_two.reconciliation_status) == ("pending", "pending")
    assert first_row is not None and first_row.merchant_stablecoin_tx_hash == first_hash
    assert (await _events_of(sessionmaker, merchant_id)).count("pay.stablecoin_settled") == 1
    assert not await redis.exists(f"kasgate:receipt:{other_txid}")
    # Still failed (and still no second payout hash) on a re-sync.
    again = await client.post(f"/v1/pay/stablecoin/settlements/{second['id']}/sync", headers=auth)
    assert again.json()["status"] == "failed" and again.json()["merchant_stablecoin_tx_hash"] is None


async def test_l1_concurrent_expiry_during_verification_is_refused_and_unlocks(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    _mock_router(app, steps_to_finish=4)
    merchant_id, auth, _, data = await _created(client, sessionmaker)
    sid = data["id"]
    txid = "b1" * 32

    class ExpiringVerifier(FakeVerifier):
        async def verify(self, **kwargs: Any) -> None:
            await super().verify(**kwargs)
            async with sessionmaker() as db:  # the quote expires (the sweeper / another request) mid-verification
                await db.execute(
                    update(StablecoinSettlement)
                    .where(StablecoinSettlement.id == uuid.UUID(sid))
                    .values(status="expired", error_code="quote_expired")
                )
                await db.commit()

    app.state.swap_buyer_verifier = ExpiringVerifier(redis)
    response = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": txid}, headers=auth
    )
    assert response.status_code == 409 and response.json()["error"] == "settlement_expired", response.text
    assert await _locks_held(redis, txid) == [False, False, False]
    async with sessionmaker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(sid))
    assert row is not None and row.status == "expired" and row.buyer_kas_txid is None
    assert "pay.kas_confirmed" not in await _events_of(sessionmaker, merchant_id)


async def test_l2_binding_against_a_direct_kas_settled_order_is_refused_and_unlocks(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    _mock_router(app, steps_to_finish=4)
    merchant_id, auth, session_id, data = await _created(client, sessionmaker)
    sid = data["id"]
    txid = "b2" * 32

    class SettlingVerifier(FakeVerifier):
        async def verify(self, **kwargs: Any) -> None:
            await super().verify(**kwargs)
            async with sessionmaker() as db:  # a direct-KAS checkout settles the order during verification
                await db.execute(
                    update(PayOrder)
                    .where(PayOrder.session_id == session_id)
                    .values(status="settled", reconciliation_status="reconciled", kas_tx_id="cc" * 32)
                )
                await db.commit()

    app.state.swap_buyer_verifier = SettlingVerifier(redis)
    response = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": txid}, headers=auth
    )
    assert response.status_code == 409 and response.json()["error"] == "order_already_settled", response.text
    assert await _locks_held(redis, txid) == [False, False, False]
    async with sessionmaker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(sid))
        order = (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()
    assert row is not None and row.buyer_kas_txid is None and row.status == "waiting"
    assert (order.status, order.reconciliation_status, order.kas_tx_id) == ("settled", "reconciled", "cc" * 32)
    assert "pay.kas_confirmed" not in await _events_of(sessionmaker, merchant_id)
    # Submitting against the already settled order is refused up front as well (no verification at all).
    verifier = FakeVerifier(redis)
    app.state.swap_buyer_verifier = verifier
    early = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "b3" * 32}, headers=auth
    )
    assert early.status_code == 409 and early.json()["error"] == "order_already_settled" and verifier.calls == []


async def test_l4_unexpected_errors_release_the_txid_locks(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.pay_routes as pay_routes

    _mock_router(app, steps_to_finish=4)
    _, auth, _, data = await _created(client, sessionmaker)
    sid = data["id"]
    app.state.swap_buyer_verifier = FakeVerifier(redis)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(pay_routes, "_verify_payment", boom)
        with pytest.raises(RuntimeError, match="boom"):
            await client.post(
                f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "c1" * 32}, headers=auth
            )
    assert await _locks_held(redis, "c1" * 32) == [False, False, False]

    # The same for an unexpected failure of the bind transaction itself.
    with monkeypatch.context() as patch:
        patch.setattr(pay_routes, "enqueue_pay_events", boom)
        with pytest.raises(RuntimeError, match="boom"):
            await client.post(
                f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "c2" * 32}, headers=auth
            )
    assert await _locks_held(redis, "c2" * 32) == [False, False, False]
    async with sessionmaker() as db:
        row = await db.get(StablecoinSettlement, uuid.UUID(sid))
    assert row is not None and row.buyer_kas_txid is None
    ok = await client.post(
        f"/v1/pay/stablecoin/settlements/{sid}/payment", json={"buyer_kas_txid": "c2" * 32}, headers=auth
    )
    assert ok.status_code == 200 and ok.json()["buyer_kas_txid"] == "c2" * 32
    assert await _locks_held(redis, "c2" * 32) == [True, True, True]  # permanent once bound


@pytest.mark.parametrize("rail", ["TRON:USDT", " tron:usdt ", "usdt:trc20", "USDT:TRC20"])
async def test_retired_tron_rail_variants_are_refused_with_unsupported_rail(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], rail: str
) -> None:
    merchant_id, auth = await _merchant(client, sessionmaker)
    quote = await client.post(
        "/v1/pay/stablecoin/quote",
        json={"settlement_rail": rail, "merchant_payout_usd": "10.00"},
        headers=auth,
    )
    assert (quote.status_code, quote.json()["error"]) == (422, "unsupported_rail")
    created = await client.post(
        "/v1/pay/stablecoin/settlements",
        json=_create_body(
            await _order(sessionmaker, merchant_id), settlement_rail=rail, merchant_payout_address=TRON_PAYOUT
        ),
        headers=auth,
    )
    assert (created.status_code, created.json()["error"]) == (422, "unsupported_rail")


async def test_active_rail_case_variant_is_accepted_on_quote(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(client, sessionmaker)
    quote = await client.post(
        "/v1/pay/stablecoin/quote",
        json={"settlement_rail": " BASE:USDC ", "merchant_payout_usd": "10.00"},
        headers=auth,
    )
    assert quote.status_code == 200, quote.text
