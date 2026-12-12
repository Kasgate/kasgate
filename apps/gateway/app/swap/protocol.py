"""The async `SwapProvider` interface every swap backend (mock, ChangeNOW, Changelly) implements."""

from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.swap.types import ProviderQuote, StablecoinRail, SwapOrderResult


@runtime_checkable
class SwapProvider(Protocol):
    """A fixed-rate, reverse-flow (exact payout) KAS -> stablecoin swap provider. Never custodial for KasGate."""

    name: str
    supported_rails: frozenset[StablecoinRail]

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        """Exact KAS deposit (sompi) that delivers exactly `merchant_payout_usd` on `rail`, with its rate id."""
        ...

    async def create_fixed_order(
        self,
        *,
        rail: StablecoinRail,
        merchant_payout_usd: Decimal,
        payout_address: str,
        refund_address: str,
        rate_id: str,
    ) -> SwapOrderResult:
        """Create the fixed-rate order; `refund_address` is the buyer's own Kaspa address (never the treasury)."""
        ...

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        """The order's current status and its hashes."""
        ...
