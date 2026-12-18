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
from tests.test_pay_checkout import pay  # noqa: F401  (pytest fixture; redefined as a test parameter)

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


# ---------------------------------------------------------------- QA follow-ups: grace window + TTL cap


async def _set_expiry(maker: Any, settlement_id: str, when: datetime) -> None:
    from sqlalchemy import update

    from app.models import StablecoinSettlement

    async with maker() as db:
        await db.execute(
            update(StablecoinSettlement)
            .where(StablecoinSettlement.id == uuid.UUID(settlement_id))
            .values(quote_expires_at=when)
        )
        await db.commit()


async def _db_row(maker: Any, settlement_id: str) -> Any:
    from app.models import StablecoinSettlement

    async with maker() as db:
        return await db.get(StablecoinSettlement, uuid.UUID(settlement_id))


async def test_poller_keeps_unpaid_settlements_open_through_the_grace_window(
    pay: Any,  # noqa: F811  (the pay fixture is imported from test_pay_checkout)
    app: Any,
    sessionmaker: Any,
    redis: Any,
) -> None:
    """Inside quote_expires_at + 300 s an unpaid settlement is NOT expired, even when its sync raises a transient
    error or it is squeezed out of the tick's batch budget; it IS expired once past quote_expires_at + 300 s."""
    from app.swap.types import SwapProviderUnavailableError
    from tests.test_wave4b_swap_router import FakeVerifier, _mock_router
    from tests.test_wave4c_pay_wiring import _locked, _merchant

    mock = _mock_router(app, steps_to_finish=3)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    merchant_id, auth = await _merchant(pay, sessionmaker)
    errored = await _locked(pay, merchant_id, auth, order_id="ORD-grace-error")
    squeezed = await _locked(pay, merchant_id, auth, order_id="ORD-grace-budget")
    errored_id = errored["stablecoin_settlement"]["settlement_id"]
    squeezed_id = squeezed["stablecoin_settlement"]["settlement_id"]
    errored_order = errored["stablecoin_settlement"]["swap_order_id"]
    now = datetime.now(UTC)
    for sid in (errored_id, squeezed_id):
        await _set_expiry(sessionmaker, sid, now - timedelta(seconds=60))  # expired 60 s ago: inside the grace window

    original = mock.peek_order_status

    async def flaky(*, swap_order_id: str) -> Any:
        if swap_order_id == errored_order:
            raise SwapProviderUnavailableError("provider timeout")
        return await original(swap_order_id=swap_order_id)

    mock.peek_order_status = flaky  # type: ignore[method-assign]
    # batch budget of 1: the second awaiting settlement is squeezed out of this tick.
    poller = SwapPoller(app.state, sessionmaker, interval_seconds=3600, batch_size=1, max_batches=1)
    report = await poller.poll_once(now=now)
    assert report.expired == 0
    assert (await _db_row(sessionmaker, errored_id)).status == "waiting"
    assert (await _db_row(sessionmaker, squeezed_id)).status == "waiting"

    # A plain successful sync inside the grace window (no deposit reported yet) also keeps it open.
    mock.peek_order_status = original  # type: ignore[method-assign]
    wide = SwapPoller(app.state, sessionmaker, interval_seconds=3600, batch_size=50, max_batches=1)
    assert (await wide.poll_once(now=now)).expired == 0
    assert (await _db_row(sessionmaker, errored_id)).status == "waiting"
    assert (await _db_row(sessionmaker, squeezed_id)).status == "waiting"

    # Past the grace window both are expired.
    later = now + timedelta(seconds=UNPAID_POLL_GRACE_SECONDS)
    done = await wide.poll_once(now=later)
    assert done.expired == 2
    assert (await _db_row(sessionmaker, errored_id)).status == "expired"
    assert (await _db_row(sessionmaker, squeezed_id)).status == "expired"


async def test_manual_txid_fallback_works_inside_the_grace_window(
    client: Any, app: Any, sessionmaker: Any, redis: Any
) -> None:
    from tests.test_wave4b_swap_router import FakeVerifier, _created, _mock_router

    _mock_router(app, steps_to_finish=3)
    app.state.swap_buyer_verifier = FakeVerifier(redis)
    _, auth, _, data = await _created(client, sessionmaker)
    await _set_expiry(sessionmaker, data["id"], datetime.now(UTC) - timedelta(seconds=60))
    txid = "c3" * 32
    paid = await client.post(
        f"/v1/pay/stablecoin/settlements/{data['id']}/payment", json={"buyer_kas_txid": txid}, headers=auth
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["buyer_kas_txid"] == txid


async def test_open_stablecoin_settlement_caps_the_deposit_window_at_one_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings()
    provider = _StubProvider(quote_ttl_seconds=120, order_ttl_seconds=7 * 24 * 3600)
    router = StablecoinSettlementRouter(settings=s, providers=[provider], oracle=GatewayRateOracleFeed(_fixed_rate))

    class _FakeSession:
        def add(self, obj: Any) -> None:
            return None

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
    from app.pay_routes import MAX_SWAP_QUOTE_TTL_SECONDS

    assert MAX_SWAP_QUOTE_TTL_SECONDS == 3600
    before = datetime.now(UTC)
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
    after = datetime.now(UTC)
    assert provider.last_order_valid_until is not None
    assert provider.last_order_valid_until > before + timedelta(seconds=3600)
    assert before + timedelta(seconds=3600) <= row.quote_expires_at <= after + timedelta(seconds=3600)
