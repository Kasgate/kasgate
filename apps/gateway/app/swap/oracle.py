"""Oracle bounds for stablecoin swaps: >= 3 of 4 sources, <= 100 bps dispersion, <= 60 s old, or fail closed.

`MultiSourceOracleFeed` reads the SAME four KAS/USD sources the gateway oracle uses (`app.oracle.configured_sources`:
CoinGecko, CoinPaprika, Kraken, MEXC) but keeps every per-source rate, so dispersion and the source count can be
checked. `GatewayRateOracleFeed` is the testnet-10 mock-mode feed: it mirrors the gateway's cached KAS/USD rate onto the
four source names (sources_used = 4, dispersion 0).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Final, Protocol

import httpx

from app.config import Settings
from app.oracle import OracleSource, configured_sources, median_rate
from app.swap.types import BPS, OracleQuote, SwapOracleError

logger = logging.getLogger("kasgate.swap.oracle")

ORACLE_SOURCE_NAMES: Final[tuple[str, ...]] = ("coingecko", "coinpaprika", "kraken", "mexc")
TOTAL_SOURCES: Final = len(ORACLE_SOURCE_NAMES)


class OracleFeed(Protocol):
    async def snapshot(self) -> OracleQuote: ...


def dispersion_bps(rates: list[Decimal]) -> int:
    """`ceil((max - min) / median * 10_000)` over the valid source rates (0 for fewer than 2)."""
    if len(rates) < 2:
        return 0
    mid = median_rate(rates)
    if mid <= 0:
        raise SwapOracleError("oracle median is not positive")
    return int(((max(rates) - min(rates)) / mid * BPS).to_integral_value(rounding=ROUND_CEILING))


def build_quote(source_rates: dict[str, Decimal], *, total_sources: int, observed_at: datetime) -> OracleQuote:
    valid = {name: rate for name, rate in source_rates.items() if rate > 0}
    rates = list(valid.values())
    return OracleQuote(
        kas_usd_rate=median_rate(rates) if rates else Decimal(0),
        sources_used=len(rates),
        total_sources=total_sources,
        dispersion_bps=dispersion_bps(rates),
        observed_at=observed_at,
        source_rates=valid,
    )


class OracleBoundsValidator:
    def __init__(
        self,
        *,
        min_sources: int = 3,
        max_dispersion_bps: int = 100,
        max_age_seconds: int = 60,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.min_sources = min_sources
        self.max_dispersion_bps = max_dispersion_bps
        self.max_age_seconds = max_age_seconds
        self._now = now or (lambda: datetime.now(UTC))

    def validate(self, quote: OracleQuote) -> OracleQuote:
        """Return `quote` if every bound holds; raise SwapOracleError (fail closed) otherwise."""
        if quote.kas_usd_rate <= 0:
            raise SwapOracleError("oracle KAS/USD rate is not positive")
        if quote.sources_used < self.min_sources:
            raise SwapOracleError(
                f"only {quote.sources_used}/{quote.total_sources} oracle sources answered; {self.min_sources} required"
            )
        if quote.dispersion_bps > self.max_dispersion_bps:
            raise SwapOracleError(f"oracle dispersion {quote.dispersion_bps} bps exceeds {self.max_dispersion_bps} bps")
        age = self._now() - quote.observed_at
        if age > timedelta(seconds=self.max_age_seconds):
            raise SwapOracleError(f"oracle quote is {age.total_seconds():.0f}s old; max {self.max_age_seconds}s")
        if age < timedelta(seconds=-5):
            raise SwapOracleError("oracle quote is timestamped in the future")
        return quote


class MultiSourceOracleFeed:
    """Live four-source feed; each failing source is simply absent from the quote (the validator counts them)."""

    def __init__(
        self, settings: Settings, http_client: httpx.AsyncClient, *, now: Callable[[], datetime] | None = None
    ) -> None:
        self._settings = settings
        self._http = http_client
        self._now = now or (lambda: datetime.now(UTC))

    async def _one(self, source: OracleSource) -> Decimal:
        response = await self._http.get(
            source.url,
            timeout=self._settings.oracle_timeout_seconds,
            headers={"User-Agent": "KasGate-SwapOracle/1.0", "Accept": "application/json"},
        )
        response.raise_for_status()
        rate = source.parse(response.json())
        if rate is None:
            raise ValueError(f"{source.name} returned no positive USD rate")
        return rate

    async def snapshot(self) -> OracleQuote:
        sources = configured_sources(self._settings)
        results = await asyncio.gather(*(self._one(source) for source in sources), return_exceptions=True)
        rates: dict[str, Decimal] = {}
        for source, result in zip(sources, results, strict=True):
            if isinstance(result, Decimal):
                rates[source.name] = result
            else:
                logger.warning("swap oracle source %s failed: %s", source.name, type(result).__name__)
        return build_quote(rates, total_sources=TOTAL_SOURCES, observed_at=self._now())


class GatewayRateOracleFeed:
    """Mock-mode (testnet-10) feed: the gateway's own cached KAS/USD rate mirrored onto the four source names."""

    def __init__(self, rate: Callable[[], Awaitable[Decimal]], *, now: Callable[[], datetime] | None = None) -> None:
        self._rate = rate
        self._now = now or (lambda: datetime.now(UTC))

    async def snapshot(self) -> OracleQuote:
        try:
            rate = await self._rate()
        except Exception as exc:
            raise SwapOracleError(f"gateway KAS/USD rate unavailable: {type(exc).__name__}") from None
        return build_quote(
            dict.fromkeys(ORACLE_SOURCE_NAMES, rate), total_sources=TOTAL_SOURCES, observed_at=self._now()
        )


class StaticOracleFeed:
    """A fixed quote (tests and drills)."""

    def __init__(self, quote: OracleQuote) -> None:
        self.quote = quote

    async def snapshot(self) -> OracleQuote:
        return self.quote
