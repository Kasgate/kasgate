"""Tests for 1-output stablecoin swaps (SWAP_PROTOCOL_FEE_BPS=0), automatic deposit detection,
the 20-minute fixed-rate timer window (max(swap_order.valid_until, quote.valid_until)), and mainnet env defaults."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.pay_routes import (
    UNPAID_POLL_GRACE_SECONDS,
    StablecoinApiError,
    _try_auto_bind_from_provider,
    open_stablecoin_settlement,
    stablecoin_config,
)
from app.payments import PaymentVerificationError
from app.swap.mock_provider import mock_deposit_address
from app.swap.oracle import GatewayRateOracleFeed
from app.swap.poller import AWAITING_DEPOSIT_STATUSES, SwapPoller
from app.swap.router import StablecoinSettlementRouter
from app.swap.types import (
    ProviderQuote,
    StablecoinRail,
    SwapOrderResult,
    SwapOrderStatus,
    protocol_fee_sompi,
)
from app.swap.verifier import NodeBuyerTxVerifier
from tests.conftest import PAYER_ADDRESS

REPO_ROOT = Path(__file__).resolve().parents[3]
TREASURY = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya"
DEPOSIT = mock_deposit_address()
REFUND = PAYER_ADDRESS
PAYOUT = "0x913088cA68366E4cD5b2A509205d7fcE30C5f80B"
TXID = "ab" * 32


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "kasgate_treasury_address": TREASURY,
        "encryption_key": Fernet.generate_key().decode(),
        "database_url": "postgresql+asyncpg://localhost/test",
        "redis_url": "redis://localhost:6379/0",
        "platform_fee_bps": 75,
        "platform_fee_min_sompi": 20_000_000,
        "swap_enabled": True,
        "swap_provider_mode": "mock",
        "swap_oracle_min_sources": 1,
    }
    base.update(overrides)
    return Settings(**base)


class _StubProvider:
    name = "stub"
    supported_rails = (StablecoinRail.BASE_USDC,)

    def __init__(
        self,
        *,
        quote_ttl_seconds: int = 120,
        order_ttl_seconds: int = 1200,
        swap_input_sompi: int = 8_040_201_006,
        payin_hash: str | None = None,
        status: SwapOrderStatus = SwapOrderStatus.WAITING,
    ) -> None:
        self.quote_ttl_seconds = quote_ttl_seconds
        self.order_ttl_seconds = order_ttl_seconds
        self.swap_input_sompi = swap_input_sompi
        self.payin_hash = payin_hash
        self.status = status
        self.last_quote_valid_until: datetime | None = None
        self.last_order_valid_until: datetime | None = None

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        self.last_quote_valid_until = datetime.now(UTC) + timedelta(seconds=self.quote_ttl_seconds)
        return ProviderQuote(
            provider=self.name,
            rail=rail,
            merchant_payout_usd=merchant_payout_usd,
            swap_input_sompi=self.swap_input_sompi,
            rate_id="stub-rate-1",
            valid_until=self.last_quote_valid_until,
            min_amount_kas=Decimal("1"),
            max_amount_kas=Decimal("100000"),
            partner_commission_bps=0,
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
        self.last_order_valid_until = datetime.now(UTC) + timedelta(seconds=self.order_ttl_seconds)
        return SwapOrderResult(
            provider=self.name,
            rail=rail,
            swap_order_id="stub-order-1",
            deposit_address=DEPOSIT,
            deposit_amount_sompi=self.swap_input_sompi,
            expected_payout_amount=merchant_payout_usd,
            payout_address=payout_address,
            refund_address=refund_address,
            rate_id=rate_id,
            valid_until=self.last_order_valid_until,
            status=SwapOrderStatus.WAITING,
            raw_status="waiting",
        )

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        return SwapOrderResult(
            provider=self.name,
            rail=StablecoinRail.BASE_USDC,
            swap_order_id=swap_order_id,
            deposit_address=DEPOSIT,
            deposit_amount_sompi=self.swap_input_sompi,
            expected_payout_amount=Decimal("10.00"),
            payout_address=PAYOUT,
            refund_address=REFUND,
            rate_id="stub-rate-1",
            valid_until=datetime.now(UTC) + timedelta(minutes=20),
            status=self.status,
            raw_status=self.status.value,
            swap_tx_hash=self.payin_hash,
        )


async def _fixed_rate() -> Decimal:
    return Decimal("0.125")


async def test_default_swap_protocol_fee_bps_is_zero_while_direct_pay_stays_75() -> None:
    s = _settings()
    assert s.platform_fee_bps == 75
    assert s.swap_protocol_fee_bps == 0
    assert protocol_fee_sompi(8_040_201_006, 0, 20_000_000) == 0

    provider = _StubProvider()
    router = StablecoinSettlementRouter(settings=s, providers=[provider], oracle=GatewayRateOracleFeed(_fixed_rate))
    quote = await router.quote(StablecoinRail.BASE_USDC, Decimal("10.00"))
    assert quote.protocol_fee_sompi == 0
    assert quote.total_buyer_sompi == quote.swap_input_sompi


async def test_explicit_swap_protocol_fee_bps_restores_two_output_fee() -> None:
    s = _settings(swap_protocol_fee_bps=75)
    provider = _StubProvider()
    router = StablecoinSettlementRouter(settings=s, providers=[provider], oracle=GatewayRateOracleFeed(_fixed_rate))
    quote = await router.quote(StablecoinRail.BASE_USDC, Decimal("10.00"))
    assert quote.protocol_fee_sompi == (8_040_201_006 * 75 + 9_999) // 10_000
    assert quote.total_buyer_sompi == quote.swap_input_sompi + quote.protocol_fee_sompi


async def test_stablecoin_config_exposes_zero_swap_protocol_fee_bps(override_settings: Any) -> None:
    override_settings(platform_fee_bps="75", swap_protocol_fee_bps="0")
    cfg = await stablecoin_config()
    assert cfg.platform_fee_bps == 0


async def test_open_stablecoin_settlement_uses_longer_swap_order_valid_until(monkeypatch: pytest.MonkeyPatch) -> None:
    """When quote.valid_until is 2 min and swap_order.valid_until is 20 min, keep the 20-min window."""
    s = _settings()
    provider = _StubProvider(quote_ttl_seconds=120, order_ttl_seconds=1200)
    router = StablecoinSettlementRouter(settings=s, providers=[provider], oracle=GatewayRateOracleFeed(_fixed_rate))

    captured: list[Any] = []

    class _FakeSession:
        def add(self, obj: Any) -> None:
            captured.append(obj)

        async def flush(self) -> None:
            return None

        async def refresh(self, obj: Any) -> None:
            return None

        def expunge(self, obj: Any) -> None:
            return None

    class _FakeCtx:
        async def __aenter__(self) -> _FakeSession:
            return _FakeSession()

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakeMaker:
        def begin(self) -> _FakeCtx:
            return _FakeCtx()

    async def _noop_caps(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("app.pay_routes.enforce_beta_caps", _noop_caps)

    row = await open_stablecoin_settlement(
        router,
        _FakeMaker(),  # type: ignore[arg-type]
        s,
        merchant_id=uuid.uuid4(),
        pay_order_id=uuid.uuid4(),
        amount_usd=Decimal("10.00"),
        rail=StablecoinRail.BASE_USDC,
        payout_address=PAYOUT,
        refund_address=REFUND,
    )
    assert provider.last_quote_valid_until is not None
    assert provider.last_order_valid_until is not None
    assert provider.last_order_valid_until > provider.last_quote_valid_until
    assert row.quote_expires_at == provider.last_order_valid_until
    assert row.protocol_fee_sompi == 0
    assert row.total_buyer_sompi == row.swap_input_sompi


async def test_auto_bind_from_provider_runs_l1_verification_and_handles_transient_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When provider reports a 64-hex payinHash, _try_auto_bind_from_provider delegates to _claim_verify_and_bind;
    transient verification errors return (None, True) without raising so the poller retries cleanly."""
    s = _settings()
    provider = _StubProvider(payin_hash=TXID, status=SwapOrderStatus.CONFIRMING)
    router = StablecoinSettlementRouter(settings=s, providers=[provider], oracle=GatewayRateOracleFeed(_fixed_rate))

    class _DummyRow:
        id = uuid.uuid4()
        provider = "stub"
        swap_order_id = "stub-order-1"
        rail = StablecoinRail.BASE_USDC.value
        swap_deposit_address = DEPOSIT
        merchant_payout_address = PAYOUT
        buyer_refund_address = REFUND
        swap_input_sompi = 8_040_201_006
        protocol_fee_sompi = 0
        total_buyer_sompi = 8_040_201_006
        merchant_payout_usd = Decimal("10.00")
        buyer_kas_txid = None

    class _DummyOrder:
        status = "pending"
        session_id = "sess_1"

    bound_calls: list[str] = []

    async def _transient_bind(*args: Any, **kwargs: Any) -> Any:
        bound_calls.append(args[7])
        raise StablecoinApiError(409, "payment_not_found", "not yet confirmed")

    monkeypatch.setattr("app.pay_routes._claim_verify_and_bind", _transient_bind)
    row_out, saw_payin = await _try_auto_bind_from_provider(
        router,
        NodeBuyerTxVerifier(None),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _DummyRow(),  # type: ignore[arg-type]
        _DummyOrder(),  # type: ignore[arg-type]
        s,
    )
    assert row_out is None and saw_payin is True
    assert bound_calls == [TXID]

    sentinel = _DummyRow()

    async def _ok_bind(*args: Any, **kwargs: Any) -> Any:
        bound_calls.append(args[7])
        return sentinel

    monkeypatch.setattr("app.pay_routes._claim_verify_and_bind", _ok_bind)
    row_out2, saw_payin2 = await _try_auto_bind_from_provider(
        router,
        NodeBuyerTxVerifier(None),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _DummyRow(),  # type: ignore[arg-type]
        _DummyOrder(),  # type: ignore[arg-type]
        s,
    )
    assert row_out2 is sentinel and saw_payin2 is True
    assert bound_calls == [TXID, TXID]


async def test_node_verifier_accepts_single_output_when_protocol_fee_is_zero() -> None:
    class _FakeUtxos:
        async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
            if address == DEPOSIT:
                return [{"outpoint": {"transactionId": TXID, "index": 0}, "utxoEntry": {"amount": 8_040_201_006}}]
            return []

    verifier = NodeBuyerTxVerifier(_FakeUtxos())
    await verifier.verify(
        tx_id=TXID,
        deposit_address=DEPOSIT,
        swap_input_sompi=8_040_201_006,
        treasury_address=TREASURY,
        protocol_fee_sompi=0,
        deposit_confirmed_by_provider=False,
        provider_payin_txid=None,
    )
    with pytest.raises(PaymentVerificationError):
        await verifier.verify(
            tx_id="ff" * 32,
            deposit_address=DEPOSIT,
            swap_input_sompi=8_040_201_006,
            treasury_address=TREASURY,
            protocol_fee_sompi=0,
            deposit_confirmed_by_provider=False,
            provider_payin_txid=None,
        )


def test_poller_constants_and_mainnet_env_template() -> None:
    assert "waiting" in AWAITING_DEPOSIT_STATUSES
    assert UNPAID_POLL_GRACE_SECONDS == 300
    assert hasattr(SwapPoller, "_awaiting_deposit")

    body = (REPO_ROOT / "infra" / ".env.mainnet.example").read_text(encoding="utf-8")
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in body.splitlines()
        if line and not line.startswith("#") and "=" in line
    }
    assert values["SWAP_PROTOCOL_FEE_BPS"] == "0"
    assert values["SWAP_MAX_SPREAD_BPS"] == "800"
    assert values["PLATFORM_FEE_BPS"] == "75"
    lowered = body.lower()
    for forbidden in ("changenow", "changelly", "0.4%"):
        assert forbidden not in lowered
