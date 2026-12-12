"""KasGate Pay Wave 4B: non-custodial KAS -> USDC/USDT swap routing with 3-hash settlement reconciliation.

KasGate never takes custody of buyer KAS or merchant stablecoins. The buyer signs ONE atomic Kaspa L1 transaction with
two outputs: the exact fixed-rate swap input to the swap provider's deposit address, and the KasGate protocol fee to
KASGATE_TREASURY_ADDRESS. The provider pays the merchant the exact invoice amount in USDC (Base) or USDT (TRC20).

Modules: `types` (rails, statuses, quotes, errors), `addresses` (payout/refund address validation), `protocol` (the
`SwapProvider` interface), `mock_provider` (TN10 default), `changenow` (primary), `changelly` (fallback), `oracle`
(oracle bounds), `circuit` (per-provider circuit breaker), `caps` (Beta volume caps), `verifier` (buyer 2-output
transaction check) and `router` (`StablecoinSettlementRouter`, the orchestration).
"""

from app.swap.types import (
    RAIL_PRIORITY,
    InvalidPayoutAddressError,
    InvalidRefundAddressError,
    OracleQuote,
    ProviderQuote,
    StablecoinRail,
    SwapCapExceededError,
    SwapCircuitOpenError,
    SwapError,
    SwapLiquidityBoundsError,
    SwapOracleError,
    SwapOrderResult,
    SwapOrderStatus,
    SwapProviderUnavailableError,
    SwapQuote,
    SwapQuoteError,
    SwapSpreadExceededError,
)

__all__ = [
    "RAIL_PRIORITY",
    "InvalidPayoutAddressError",
    "InvalidRefundAddressError",
    "OracleQuote",
    "ProviderQuote",
    "StablecoinRail",
    "SwapCapExceededError",
    "SwapCircuitOpenError",
    "SwapError",
    "SwapLiquidityBoundsError",
    "SwapOracleError",
    "SwapOrderResult",
    "SwapOrderStatus",
    "SwapProviderUnavailableError",
    "SwapQuote",
    "SwapQuoteError",
    "SwapSpreadExceededError",
]
