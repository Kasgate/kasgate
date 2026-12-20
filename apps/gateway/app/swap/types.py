"""Rails, statuses, quotes, orders and errors of the stablecoin swap router (all money is int sompi or Decimal)."""

from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

SOMPI_PER_KAS: Final = 100_000_000
BPS: Final = 10_000
USD_QUANTUM: Final = Decimal("0.000001")  # USDC / USDT have 6 decimals
KAS_QUANTUM: Final = Decimal("0.00000001")


class StablecoinRail(StrEnum):
    BASE_USDC = "base:usdc"
    BASE_USDT = "base:usdt"
    BNB_USDT = "bnb:usdt"
    SOLANA_USDT = "solana:usdt"
    TRON_USDT = "tron:usdt"


# Priority order: USDC on Base, USDT on Base, USDT on BNB Smart Chain, and USDT on Solana are live.
RAIL_PRIORITY: Final[tuple[StablecoinRail, ...]] = (
    StablecoinRail.BASE_USDC,
    StablecoinRail.BASE_USDT,
    StablecoinRail.BNB_USDT,
    StablecoinRail.SOLANA_USDT,
    StablecoinRail.TRON_USDT,
)
ACTIVE_RAILS: Final[tuple[StablecoinRail, ...]] = (
    StablecoinRail.BASE_USDC,
    StablecoinRail.BASE_USDT,
    StablecoinRail.BNB_USDT,
    StablecoinRail.SOLANA_USDT,
)
# Rails offered for NEW quotes and settlements (config lists these). tron:usdt (USDT on TRC20) is retired at
# launch; existing tron:usdt settlements stay readable and keep syncing.


class SwapOrderStatus(StrEnum):
    CREATED = "created"
    WAITING = "waiting"
    CONFIRMING = "confirming"
    EXCHANGING = "exchanging"
    SENDING = "sending"
    FINISHED = "finished"
    FAILED = "failed"
    REFUNDED = "refunded"
    EXPIRED = "expired"


TERMINAL_STATUSES: Final = frozenset(
    {SwapOrderStatus.FINISHED, SwapOrderStatus.FAILED, SwapOrderStatus.REFUNDED, SwapOrderStatus.EXPIRED}
)
# Statuses that never count against the Beta volume caps.
RELEASED_STATUSES: Final = frozenset({SwapOrderStatus.FAILED, SwapOrderStatus.REFUNDED, SwapOrderStatus.EXPIRED})
# Lifecycle order of the non-terminal statuses (a sync never moves a settlement backwards).
STATUS_RANK: Final[dict[SwapOrderStatus, int]] = {
    SwapOrderStatus.CREATED: 0,
    SwapOrderStatus.WAITING: 1,
    SwapOrderStatus.CONFIRMING: 2,
    SwapOrderStatus.EXCHANGING: 3,
    SwapOrderStatus.SENDING: 4,
    SwapOrderStatus.FINISHED: 5,
    SwapOrderStatus.FAILED: 5,
    SwapOrderStatus.REFUNDED: 5,
    SwapOrderStatus.EXPIRED: 5,
}

PROVIDER_MOCK: Final = "mock"
PROVIDER_CHANGENOW: Final = "changenow"
PROVIDER_CHANGELLY: Final = "changelly"
PROVIDER_NAMES: Final[tuple[str, ...]] = (PROVIDER_MOCK, PROVIDER_CHANGENOW, PROVIDER_CHANGELLY)


def ceil_div(numerator: int, denominator: int) -> int:
    """Exact integer ceiling division for non-negative numerators and positive denominators."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -(-numerator // denominator)


def kas_to_sompi_ceil(kas: Decimal) -> int:
    """KAS -> sompi, rounding UP (the buyer never under-pays a provider deposit)."""
    return int((kas * SOMPI_PER_KAS).to_integral_value(rounding=ROUND_CEILING))


def sompi_to_kas(sompi: int) -> Decimal:
    return (Decimal(sompi) / SOMPI_PER_KAS).quantize(KAS_QUANTUM)


def protocol_fee_sompi(swap_input_sompi: int, fee_bps: int, fee_min_sompi: int) -> int:
    """Output 2: exactly `ceil(X * PLATFORM_FEE_BPS / 10_000)` when that reaches PLATFORM_FEE_MIN_SOMPI (from 26.67 KAS
    at 75 bps with the 0.2 KAS floor); otherwise the KasGate Pay fee is waived: exactly 0 and the settlement has no
    Output 2 at all (also when `fee_bps == 0`, the testnet-10 launch tier).
    """
    if swap_input_sompi <= 0:
        raise ValueError("swap_input_sompi must be positive")
    if fee_bps == 0:
        return 0
    pct = (swap_input_sompi * fee_bps + BPS - 1) // BPS
    return pct if pct >= fee_min_sompi else 0


class SwapError(Exception):
    """Base of every swap-router failure. `code` is a stable machine-readable error code; `status_code` the HTTP one."""

    code: str = "swap_error"
    status_code: int = 502

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SwapQuoteError(SwapError):
    code = "swap_quote_failed"


class SwapSpreadExceededError(SwapError):
    code = "swap_spread_exceeded"


class SwapOracleError(SwapError):
    code = "swap_oracle_unavailable"
    status_code = 503


class SwapLiquidityBoundsError(SwapError):
    code = "swap_liquidity_bounds"
    status_code = 422


class SwapCircuitOpenError(SwapError):
    code = "swap_circuit_open"
    status_code = 503


class SwapCapExceededError(SwapError):
    code = "swap_cap_exceeded"
    status_code = 422


class SwapProviderUnavailableError(SwapError):
    code = "swap_provider_unavailable"
    status_code = 503


class InvalidRefundAddressError(SwapError):
    code = "invalid_refund_address"
    status_code = 422


class InvalidPayoutAddressError(SwapError):
    code = "invalid_payout_address"
    status_code = 422


class UnsupportedRailError(SwapError):
    code = "unsupported_rail"
    status_code = 422


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OracleQuote(_Frozen):
    """A multi-source KAS/USD observation (USD per 1 KAS)."""

    kas_usd_rate: Decimal
    sources_used: int = Field(ge=0)
    total_sources: int = Field(ge=1)
    dispersion_bps: int = Field(ge=0)
    observed_at: datetime
    source_rates: dict[str, Decimal]


class SwapQuoteRequest(_Frozen):
    rail: StablecoinRail
    merchant_payout_usd: Decimal = Field(gt=0)


class ProviderQuote(_Frozen):
    """A provider's fixed-rate reverse quote: deposit `swap_input_sompi` to deliver exactly `merchant_payout_usd`."""

    provider: str
    rail: StablecoinRail
    merchant_payout_usd: Decimal = Field(gt=0)
    swap_input_sompi: int = Field(gt=0)
    rate_id: str = Field(min_length=1, max_length=1024)
    valid_until: datetime
    min_amount_kas: Decimal = Field(ge=0)
    max_amount_kas: Decimal = Field(gt=0)
    partner_commission_bps: int = Field(default=0, ge=0)

    @property
    def swap_input_kas(self) -> Decimal:
        return sompi_to_kas(self.swap_input_sompi)


class SwapQuote(_Frozen):
    """A router quote: the provider quote plus oracle/spread checks and the atomic 2-output split."""

    provider: str
    rail: StablecoinRail
    merchant_payout_usd: Decimal
    swap_input_sompi: int = Field(gt=0)
    protocol_fee_sompi: int = Field(ge=0)
    total_buyer_sompi: int = Field(gt=0)
    implied_kas_usd: Decimal
    oracle_kas_usd: Decimal
    oracle_sources_used: int
    oracle_dispersion_bps: int
    spread_bps: int = Field(ge=0)
    rate_id: str
    valid_until: datetime
    min_amount_kas: Decimal
    max_amount_kas: Decimal
    partner_commission_bps: int = 0
    treasury_address: str


class SwapOrderRequest(_Frozen):
    rail: StablecoinRail
    merchant_payout_usd: Decimal = Field(gt=0)
    payout_address: str
    refund_address: str
    rate_id: str


class SwapOrderResult(_Frozen):
    """A provider order (on creation and on every status poll)."""

    provider: str
    swap_order_id: str = Field(min_length=1, max_length=128)
    rail: StablecoinRail
    deposit_address: str = Field(min_length=1, max_length=128)
    deposit_amount_sompi: int = Field(gt=0)
    expected_payout_amount: Decimal
    payout_address: str
    refund_address: str
    rate_id: str
    valid_until: datetime
    status: SwapOrderStatus
    swap_tx_hash: str | None = None
    merchant_stablecoin_tx_hash: str | None = None
    raw_status: str
