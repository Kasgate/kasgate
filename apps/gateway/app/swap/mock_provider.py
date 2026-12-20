"""`MockSwapProvider`: the deterministic testnet-10 swap backend (the default, so nothing waits on partner keys).

Quotes are fixed-rate reverse quotes at the gateway's KAS/USD rate minus a configurable spread; ids and hashes are
deterministic (sha256 of the order inputs), and `merchant_stablecoin_tx_hash` has the rail's format (`0x` + 64 hex
for base:usdc, 64 hex for tron:usdt). The deposit address is a fixed testnet-10 address, never the treasury.
Refused on kaspa:mainnet (config.mainnet_strict and the constructor both refuse it).
"""

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Final

import httpx

from app.swap.addresses import base58_encode
from app.swap.changenow import API_KEY_HEADER, FROM_CURRENCY, FROM_NETWORK, RAIL_TICKERS
from app.swap.http_common import positive_decimal, redact
from app.swap.types import (
    BPS,
    PROVIDER_MOCK,
    SOMPI_PER_KAS,
    ProviderQuote,
    StablecoinRail,
    SwapOrderResult,
    SwapOrderStatus,
    SwapProviderUnavailableError,
    SwapQuoteError,
    kas_to_sompi_ceil,
)

# A fixed testnet-10 deposit address (P2PK of the public test secret 0x0d * 32): distinct from any treasury.
MOCK_DEPOSIT_SECRET_HEX: Final = "0d" * 32
MOCK_QUOTE_TTL_SECONDS: Final = 600
# The txid a confirm is verifying right now, per task: (swap_order_id, txid). Never shared between confirms.
_CANDIDATE_PAYIN: ContextVar[tuple[str, str] | None] = ContextVar("mock_swap_candidate_payin", default=None)
MOCK_LIFECYCLE: Final[tuple[SwapOrderStatus, ...]] = (
    SwapOrderStatus.CONFIRMING,
    SwapOrderStatus.EXCHANGING,
    SwapOrderStatus.SENDING,
    SwapOrderStatus.FINISHED,
)


def mock_deposit_address() -> str:
    from kaspa import PrivateKey

    return str(PrivateKey(MOCK_DEPOSIT_SECRET_HEX).to_address("testnet").to_string())


def _digest(*parts: str) -> str:
    return hashlib.sha256("\n".join(("kasgate-mock-swap-v1", *parts)).encode()).hexdigest()



logger = logging.getLogger(__name__)
LIVE_QUOTE_RATE_PREFIX: Final = "mockcn_"
DEFAULT_LIVE_QUOTE_CACHE_TTL_SECONDS: Final = 30.0


class ChangeNowReadOnlyQuoteFetcher:
    """Read-only ChangeNOW v2 `estimated-amount` fetcher for TN10 mock quotes.

    Strictly read-only: NEVER calls POST /exchange and NEVER returns a deposit address.
    Caches successful quotes briefly and returns None on any error so MockSwapProvider falls back cleanly.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.changenow.io/v2",
        http_client: httpx.AsyncClient,
        timeout_seconds: float = 5.0,
        cache_ttl_seconds: float = DEFAULT_LIVE_QUOTE_CACHE_TTL_SECONDS,
    ) -> None:
        self._api_key = api_key.strip()
        self._base = base_url.rstrip("/")
        self._http = http_client
        self._timeout = timeout_seconds
        self._ttl = cache_ttl_seconds
        self._cache: dict[tuple[StablecoinRail, Decimal], tuple[float, int]] = {}

    async def fetch_swap_input_sompi(self, rail: StablecoinRail, merchant_payout_usd: Decimal) -> int | None:
        if not self._api_key or rail not in RAIL_TICKERS:
            return None
        key = (rail, merchant_payout_usd)
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        to_currency, to_network = RAIL_TICKERS[rail]
        params = {
            "fromCurrency": FROM_CURRENCY,
            "fromNetwork": FROM_NETWORK,
            "toCurrency": to_currency,
            "toNetwork": to_network,
            "toAmount": format(merchant_payout_usd, "f"),
            "flow": "fixed-rate",
            "type": "reverse",
        }
        headers = {API_KEY_HEADER: self._api_key, "Accept": "application/json"}
        try:
            response = await self._http.get(
                f"{self._base}/exchange/estimated-amount",
                params=params,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "TN10 read-only ChangeNOW quote failed (%s); falling back to mock rate",
                redact(type(exc).__name__, self._api_key),
            )
            return None
        if response.status_code != 200:
            logger.info(
                "TN10 read-only ChangeNOW quote returned HTTP %s for %s $%s; falling back to mock rate",
                response.status_code,
                rail.value,
                format(merchant_payout_usd, "f"),
            )
            return None
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                return None
            from_amount = positive_decimal(payload.get("fromAmount"), "fromAmount")
            sompi = kas_to_sompi_ceil(from_amount)
        except Exception:
            return None
        if len(self._cache) >= 256:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
        self._cache[key] = (now + self._ttl, sompi)
        return sompi


class MockSwapProvider:
    name: str = PROVIDER_MOCK
    supported_rails: frozenset[StablecoinRail] = frozenset(StablecoinRail)

    def __init__(
        self,
        *,
        network: str,
        rate: Callable[[], Awaitable[Decimal]],
        spread_bps: int = 50,
        min_amount_kas: Decimal = Decimal("5"),
        max_amount_kas: Decimal = Decimal("5000000"),
        steps_to_finish: int = 1,
        now: Callable[[], datetime] | None = None,
        live_quote_fetcher: Callable[[StablecoinRail, Decimal], Awaitable[int | None]] | None = None,
    ) -> None:
        if network != "kaspa:testnet-10":
            raise SwapProviderUnavailableError("the mock swap provider is testnet-10 only")
        if not 0 <= spread_bps < BPS:
            raise ValueError("spread_bps must be in [0, 10000)")
        self._rate = rate
        self.spread_bps = spread_bps
        self.min_amount_kas = min_amount_kas
        self.max_amount_kas = max_amount_kas
        self.steps_to_finish = max(1, steps_to_finish)
        self._now = now or (lambda: datetime.now(UTC))
        self._live_quote_fetcher = live_quote_fetcher
        self.deposit_address = mock_deposit_address()
        self._orders: dict[str, SwapOrderResult] = {}
        self._polls: dict[str, int] = {}
        self._sequence = 0
        self._buyer_txids: dict[str, str] = {}
        self._overrides: dict[str, str | None] = {}
        self._payout_overrides: dict[str, str] = {}
        self.fail_next: Exception | None = None

    def bind_buyer_txid(self, swap_order_id: str, buyer_kas_txid: str) -> None:
        """Record the buyer's submitted Kaspa txid: like a real provider's payinHash, the mock then reports
        `swap_tx_hash == buyer_kas_txid` once it sees the deposit. The latest submission wins (an earlier one may have
        failed verification)."""
        self._buyer_txids[swap_order_id] = buyer_kas_txid.strip().lower()

    def set_candidate_buyer_txid(self, swap_order_id: str, buyer_kas_txid: str) -> None:
        """While THIS confirm verifies its txid, the mock's read-only peek reports it as the order's payin hash (like a
        provider that saw the deposit), without touching the recorded payin of the txid that is (or gets) bound."""
        _CANDIDATE_PAYIN.set((swap_order_id, buyer_kas_txid.strip().lower()))

    def override_payin_hash(self, swap_order_id: str, payin_hash: str | None) -> None:
        """Test hook: report `payin_hash` (None: no payinHash) instead of the bound buyer txid."""
        self._overrides[swap_order_id] = payin_hash

    def override_payout_hash(self, swap_order_id: str, payout_hash: str) -> None:
        """Test hook: report `payout_hash` as the merchant's stablecoin payout hash once the order finishes."""
        self._payout_overrides[swap_order_id] = payout_hash

    def polls(self, swap_order_id: str) -> int:
        return self._polls.get(swap_order_id, 0)

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error

    async def _swap_input_sompi(self, merchant_payout_usd: Decimal) -> int:
        rate = await self._rate()
        if rate <= 0:
            raise SwapQuoteError("mock provider has no positive KAS/USD rate")
        effective = rate * (BPS - self.spread_bps) / BPS
        return int((merchant_payout_usd * SOMPI_PER_KAS / effective).to_integral_value(rounding=ROUND_CEILING))

    async def _swap_input_sompi_for_rail(
        self, rail: StablecoinRail, merchant_payout_usd: Decimal
    ) -> tuple[int, bool]:
        if self._live_quote_fetcher is not None:
            live_sompi = await self._live_quote_fetcher(rail, merchant_payout_usd)
            if live_sompi is not None and live_sompi > 0:
                return live_sompi, True
        return await self._swap_input_sompi(merchant_payout_usd), False

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        self._maybe_fail()
        swap_input, is_live = await self._swap_input_sompi_for_rail(rail, merchant_payout_usd)
        now = self._now()
        prefix = LIVE_QUOTE_RATE_PREFIX if is_live else "mockrate_"
        return ProviderQuote(
            provider=self.name,
            rail=rail,
            merchant_payout_usd=merchant_payout_usd,
            swap_input_sompi=swap_input,
            rate_id=prefix + _digest("rate", rail.value, format(merchant_payout_usd, "f"), str(swap_input))[:32],
            valid_until=now + timedelta(seconds=MOCK_QUOTE_TTL_SECONDS),
            min_amount_kas=self.min_amount_kas,
            max_amount_kas=self.max_amount_kas,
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
        self._maybe_fail()
        swap_input, _ = await self._swap_input_sompi_for_rail(rail, merchant_payout_usd)
        self._sequence += 1
        created = self._now()
        seq = str(self._sequence)
        order_id = (
            "mock_"
            + _digest("order", rail.value, payout_address, refund_address, rate_id, created.isoformat(), seq)[:32]
        )
        order = SwapOrderResult(
            provider=self.name,
            swap_order_id=order_id,
            rail=rail,
            deposit_address=self.deposit_address,
            deposit_amount_sompi=swap_input,
            expected_payout_amount=merchant_payout_usd,
            payout_address=payout_address,
            refund_address=refund_address,
            rate_id=rate_id,
            valid_until=created + timedelta(seconds=MOCK_QUOTE_TTL_SECONDS),
            status=SwapOrderStatus.WAITING,
            raw_status="waiting",
        )
        self._orders[order_id] = order
        self._polls[order_id] = 0
        return order

    @staticmethod
    def stablecoin_tx_hash(rail: StablecoinRail, swap_order_id: str) -> str:
        digest = _digest("payout", rail.value, swap_order_id)
        if rail in (StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT, StablecoinRail.BNB_USDT):
            return "0x" + digest
        if rail is StablecoinRail.SOLANA_USDT:
            sig_bytes = bytes.fromhex(digest) + bytes.fromhex(_digest("payout-hi", rail.value, swap_order_id))
            return base58_encode(sig_bytes)
        return digest

    @staticmethod
    def swap_tx_hash(swap_order_id: str) -> str:
        return _digest("swap", swap_order_id)

    def _render(self, order: SwapOrderResult, polls: int) -> SwapOrderResult:
        swap_order_id = order.swap_order_id
        if polls <= 0:
            return order
        if polls >= self.steps_to_finish:
            status = SwapOrderStatus.FINISHED
        else:
            status = MOCK_LIFECYCLE[min(polls - 1, len(MOCK_LIFECYCLE) - 2)]
        if swap_order_id in self._overrides:
            swap_hash = self._overrides[swap_order_id]
        else:
            swap_hash = self._buyer_txids.get(swap_order_id, self.swap_tx_hash(swap_order_id))
        payout_hash = (
            self._payout_overrides.get(swap_order_id, self.stablecoin_tx_hash(order.rail, swap_order_id))
            if status in (SwapOrderStatus.SENDING, SwapOrderStatus.FINISHED)
            else None
        )
        updated = order.model_copy(
            update={
                "status": status,
                "raw_status": status.value,
                "swap_tx_hash": swap_hash,
                "merchant_stablecoin_tx_hash": payout_hash if status is SwapOrderStatus.FINISHED else None,
            }
        )
        return updated

    async def peek_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        """Read-only status (the pre-verification poll): never advances the mock lifecycle (`_polls`)."""
        self._maybe_fail()
        order = self._orders.get(swap_order_id)
        if order is None:
            raise SwapProviderUnavailableError(f"mock swap order {swap_order_id} is unknown")
        polls = self._polls[swap_order_id]
        rendered = self._render(order, polls)
        candidate = _CANDIDATE_PAYIN.get()
        # Only once the mock has seen the deposit (a lifecycle step): before that it reports no payin hash at all.
        if (
            polls > 0
            and candidate is not None
            and candidate[0] == swap_order_id
            and swap_order_id not in self._overrides
        ):
            return rendered.model_copy(update={"swap_tx_hash": candidate[1]})
        return rendered

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        """Called by the router only after the buyer's 2-output transaction is verified (post-verification sync
        polls): advances one lifecycle step per poll (`steps_to_finish` polls to FINISHED). Unknown ids are unknown
        (404-like)."""
        self._maybe_fail()
        order = self._orders.get(swap_order_id)
        if order is None:
            raise SwapProviderUnavailableError(f"mock swap order {swap_order_id} is unknown")
        polls = self._polls[swap_order_id] + 1
        self._polls[swap_order_id] = polls
        updated = self._render(order, polls)
        self._orders[swap_order_id] = updated
        return updated
