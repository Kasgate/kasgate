"""`StablecoinSettlementRouter`: rail + address validation, oracle bounds, provider failover with circuit breakers,
the spread and liquidity guards and the atomic 2-output split (Beta caps are enforced by the caller's DB transaction,
see `app.swap.caps`).

Atomic 2-output split (buyer pays all):
  Output 1: `swap_input_sompi` (X, the provider's fixed-rate reverse deposit that delivers exactly S) -> deposit address
  Output 2: `protocol_fee_sompi = max(ceil(X * PLATFORM_FEE_BPS / 10_000), PLATFORM_FEE_MIN_SOMPI)` -> treasury
  Total:    `total_buyer_sompi = X + F`; the swap spread is baked into X. KasGate never holds either output.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from typing import TypeVar

import httpx

from app.config import Settings
from app.swap.addresses import parse_rail, validate_payout_address, validate_refund_address
from app.swap.changelly import ChangellyV2Provider, RsaSha256Signer
from app.swap.changenow import ChangeNowV2Provider
from app.swap.circuit import CircuitBreaker
from app.swap.mock_provider import LIVE_QUOTE_RATE_PREFIX, ChangeNowReadOnlyQuoteFetcher, MockSwapProvider
from app.swap.oracle import GatewayRateOracleFeed, MultiSourceOracleFeed, OracleBoundsValidator, OracleFeed
from app.swap.protocol import SwapProvider
from app.swap.types import (
    BPS,
    PROVIDER_MOCK,
    SOMPI_PER_KAS,
    InvalidRefundAddressError,
    OracleQuote,
    ProviderQuote,
    StablecoinRail,
    SwapCircuitOpenError,
    SwapError,
    SwapLiquidityBoundsError,
    SwapOrderResult,
    SwapProviderUnavailableError,
    SwapQuote,
    SwapQuoteError,
    SwapSpreadExceededError,
    protocol_fee_sompi,
    sompi_to_kas,
)

logger = logging.getLogger("kasgate.swap.router")

_T = TypeVar("_T")


def spread_bps(oracle_rate: Decimal, merchant_payout_usd: Decimal, swap_input_sompi: int) -> tuple[int, Decimal]:
    """(`ceil(|oracle - implied| / oracle * 10_000)`, implied KAS/USD) where implied = S / X_kas."""
    implied = merchant_payout_usd * SOMPI_PER_KAS / Decimal(swap_input_sompi)
    deviation = abs(oracle_rate - implied) / oracle_rate * BPS
    return int(deviation.to_integral_value(rounding=ROUND_CEILING)), implied.quantize(Decimal("0.00000001"))


class StablecoinSettlementRouter:
    def __init__(
        self,
        *,
        settings: Settings,
        providers: Sequence[SwapProvider],
        oracle: OracleFeed,
        breaker: CircuitBreaker | None = None,
        validator: OracleBoundsValidator | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if not providers:
            raise SwapProviderUnavailableError("no swap provider is configured")
        self.settings = settings
        self.providers = tuple(providers)
        self.oracle = oracle
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=settings.swap_circuit_failure_threshold,
            cooldown_seconds=settings.swap_circuit_cooldown_seconds,
        )
        self.validator = validator or OracleBoundsValidator(
            min_sources=settings.swap_oracle_min_sources,
            max_dispersion_bps=settings.swap_oracle_max_dispersion_bps,
            max_age_seconds=settings.swap_oracle_max_age_seconds,
        )
        self._now = now or (lambda: datetime.now(UTC))

    # ------------------------------------------------------------ inputs

    def validate_inputs(
        self, rail: str, payout_address: str, refund_address: str | None
    ) -> tuple[StablecoinRail, str, str]:
        """(rail, merchant payout address, buyer refund address), all strictly validated (deposit checked later)."""
        parsed = parse_rail(rail)
        payout = validate_payout_address(parsed, payout_address)
        refund = validate_refund_address(
            refund_address,
            prefix=self.settings.address_prefix,
            treasury_address=self.settings.kasgate_treasury_address,
        )
        return parsed, payout, refund

    def provider(self, name: str) -> SwapProvider:
        for provider in self.providers:
            if provider.name == name:
                return provider
        raise SwapProviderUnavailableError(f"swap provider {name!r} is not configured on this gateway")

    # ------------------------------------------------------------ checks

    async def oracle_quote(self) -> OracleQuote:
        return self.validator.validate(await self.oracle.snapshot())

    def check_quote(self, quote: ProviderQuote, oracle: OracleQuote, swap_input_sompi: int | None = None) -> SwapQuote:
        """Liquidity bounds, KIP-9 output floor, spread guard and the 2-output split for one provider quote."""
        x = quote.swap_input_sompi if swap_input_sompi is None else swap_input_sompi
        if quote.partner_commission_bps != 0:
            raise SwapQuoteError("KasGate takes 0% partner commission; the provider quote carries a markup")
        x_kas = sompi_to_kas(x)
        if not quote.min_amount_kas <= x_kas <= quote.max_amount_kas:
            raise SwapLiquidityBoundsError(
                f"swap input {x_kas} KAS is outside {quote.provider}'s bounds "
                f"[{quote.min_amount_kas}, {quote.max_amount_kas}] KAS"
            )
        if x < self.settings.min_output_sompi:
            raise SwapLiquidityBoundsError("swap input is below the KIP-9 minimum output")
        spread, implied = spread_bps(oracle.kas_usd_rate, quote.merchant_payout_usd, x)
        is_mock_live_quote = (
            self.settings.swap_provider_mode == "mock"
            and quote.provider == PROVIDER_MOCK
            and quote.rate_id.startswith(LIVE_QUOTE_RATE_PREFIX)
        )
        if not is_mock_live_quote and spread > self.settings.swap_max_spread_bps:
            raise SwapSpreadExceededError(
                f"{quote.provider} spread {spread} bps exceeds the {self.settings.swap_max_spread_bps} bps guard"
            )
        fee = protocol_fee_sompi(x, self.settings.swap_protocol_fee_bps, self.settings.platform_fee_min_sompi)
        return SwapQuote(
            provider=quote.provider,
            rail=quote.rail,
            merchant_payout_usd=quote.merchant_payout_usd,
            swap_input_sompi=x,
            protocol_fee_sompi=fee,
            total_buyer_sompi=x + fee,
            implied_kas_usd=implied,
            oracle_kas_usd=oracle.kas_usd_rate,
            oracle_sources_used=oracle.sources_used,
            oracle_dispersion_bps=oracle.dispersion_bps,
            spread_bps=spread,
            rate_id=quote.rate_id,
            valid_until=quote.valid_until,
            min_amount_kas=quote.min_amount_kas,
            max_amount_kas=quote.max_amount_kas,
            partner_commission_bps=quote.partner_commission_bps,
            treasury_address=self.settings.kasgate_treasury_address,
        )

    # ------------------------------------------------------------ failover

    async def _failover(
        self, rail: StablecoinRail, attempt: Callable[[SwapProvider, OracleQuote], Awaitable[_T]]
    ) -> _T:
        oracle = await self.oracle_quote()
        candidates = [provider for provider in self.providers if rail in provider.supported_rails]
        if not candidates:
            raise SwapProviderUnavailableError(f"no configured swap provider supports {rail.value}")
        attempted = 0
        last_error: SwapError | None = None
        for provider in candidates:
            if self.breaker.is_open(provider.name):
                continue
            attempted += 1
            try:
                result = await attempt(provider, oracle)
            except SwapSpreadExceededError as exc:
                self.breaker.trip(provider.name)
                logger.warning("swap provider %s tripped: %s", provider.name, exc.message)
                last_error = exc
            except SwapLiquidityBoundsError as exc:
                last_error = exc
            except (SwapProviderUnavailableError, SwapQuoteError) as exc:
                self.breaker.record_failure(provider.name)
                logger.warning("swap provider %s failed: %s", provider.name, exc.message)
                last_error = exc
            else:
                self.breaker.record_success(provider.name)
                return result
        if attempted == 0 or last_error is None:
            raise SwapCircuitOpenError("every swap provider's circuit breaker is open; retry later")
        raise last_error

    async def quote(self, rail: StablecoinRail, merchant_payout_usd: Decimal) -> SwapQuote:
        async def attempt(provider: SwapProvider, oracle: OracleQuote) -> SwapQuote:
            quote = await provider.get_fixed_quote(rail=rail, merchant_payout_usd=merchant_payout_usd)
            return self.check_quote(quote, oracle)

        return await self._failover(rail, attempt)

    async def open_order(
        self, rail: StablecoinRail, merchant_payout_usd: Decimal, payout_address: str, refund_address: str
    ) -> tuple[SwapQuote, SwapOrderResult]:
        """Quote, guard and create the provider's fixed-rate order (failover across providers)."""

        async def attempt(provider: SwapProvider, oracle: OracleQuote) -> tuple[SwapQuote, SwapOrderResult]:
            provider_quote = await provider.get_fixed_quote(rail=rail, merchant_payout_usd=merchant_payout_usd)
            self.check_quote(provider_quote, oracle)
            order = await provider.create_fixed_order(
                rail=rail,
                merchant_payout_usd=merchant_payout_usd,
                payout_address=payout_address,
                refund_address=refund_address,
                rate_id=provider_quote.rate_id,
            )
            if order.rail is not rail or order.expected_payout_amount != merchant_payout_usd:
                raise SwapQuoteError(f"{provider.name} order does not match the requested rail / exact payout")
            # The order's deposit amount is what the buyer pays: re-run every guard on it.
            final = self.check_quote(provider_quote, oracle, swap_input_sompi=order.deposit_amount_sompi)
            deposit = self._validated_deposit_address(provider.name, order.deposit_address, refund_address)
            validate_refund_address(
                refund_address,
                prefix=self.settings.address_prefix,
                treasury_address=self.settings.kasgate_treasury_address,
                deposit_address=deposit,
            )
            valid_until = min(provider_quote.valid_until, order.valid_until)
            return final.model_copy(update={"valid_until": valid_until, "rate_id": order.rate_id}), order.model_copy(
                update={"deposit_address": deposit}
            )

        return await self._failover(rail, attempt)

    def _validated_deposit_address(self, provider_name: str, deposit_address: str, refund_address: str) -> str:
        """The provider-returned swap deposit address, checked exactly like the buyer's refund address: a valid
        Kaspa address with the active network prefix (checksum verified), never the KasGate treasury and never the
        buyer's refund address. A bad deposit address is a provider fault (SwapQuoteError), so failover continues."""
        treasury = self.settings.kasgate_treasury_address.strip().lower()
        try:
            deposit = validate_refund_address(
                deposit_address, prefix=self.settings.address_prefix, treasury_address=treasury
            )
        except InvalidRefundAddressError as exc:
            if deposit_address.strip().lower() == treasury:
                raise SwapQuoteError(f"{provider_name} returned the KasGate treasury as its deposit address") from None
            raise SwapQuoteError(
                f"{provider_name} returned an invalid swap deposit address for this network: {exc.message}"
            ) from None
        if deposit == refund_address.strip().lower():
            raise InvalidRefundAddressError("buyer_refund_address must be buyer-owned, never the swap deposit address")
        return deposit

    def bind_buyer_txid(self, provider_name: str, swap_order_id: str, buyer_kas_txid: str) -> None:
        """Tell a provider that records submissions (the testnet-10 mock) which buyer txid was submitted, so its
        reported payin hash is bound to it. Live providers learn their payinHash from the chain."""
        binder = getattr(self.provider(provider_name), "bind_buyer_txid", None)
        if callable(binder):
            binder(swap_order_id, buyer_kas_txid)

    def set_candidate_buyer_txid(self, provider_name: str, swap_order_id: str, buyer_kas_txid: str) -> None:
        """Tell a provider that records submissions (the testnet-10 mock) which txid the current confirm is verifying:
        task-local, so it never overwrites the payin record of the bound txid."""
        setter = getattr(self.provider(provider_name), "set_candidate_buyer_txid", None)
        if callable(setter):
            setter(swap_order_id, buyer_kas_txid)

    async def peek_order_status(self, provider_name: str, swap_order_id: str) -> SwapOrderResult:
        """Read-only status for the pre-verification poll: a provider with a side-effect-free peek (the mock, whose
        status poll advances its lifecycle) is peeked; live providers' status reads have no side effects."""
        provider = self.provider(provider_name)
        peek = getattr(provider, "peek_order_status", None)
        if not callable(peek):
            return await self.order_status(provider_name, swap_order_id)
        try:
            result = await peek(swap_order_id=swap_order_id)
        except (SwapProviderUnavailableError, SwapQuoteError):
            self.breaker.record_failure(provider.name)
            raise
        if not isinstance(result, SwapOrderResult) or result.swap_order_id != swap_order_id:
            raise SwapQuoteError("provider answered for a different swap order")
        return result

    async def order_status(self, provider_name: str, swap_order_id: str) -> SwapOrderResult:
        provider = self.provider(provider_name)
        try:
            result = await provider.get_order_status(swap_order_id=swap_order_id)
        except (SwapProviderUnavailableError, SwapQuoteError):
            self.breaker.record_failure(provider.name)
            raise
        if result.swap_order_id != swap_order_id:
            raise SwapQuoteError("provider answered for a different swap order")
        return result


def build_router(
    settings: Settings, *, http_client: httpx.AsyncClient, rate: Callable[[], Awaitable[Decimal]]
) -> StablecoinSettlementRouter:
    """Mock mode (testnet-10 default): `MockSwapProvider` + the gateway rate. Live: ChangeNOW -> Changelly."""
    if settings.swap_provider_mode == "mock":
        live_quote_fetcher = None
        if settings.changenow_api_key is not None:
            fetcher = ChangeNowReadOnlyQuoteFetcher(
                api_key=settings.changenow_api_key.get_secret_value(),
                base_url=settings.changenow_base_url,
                http_client=http_client,
                timeout_seconds=min(settings.swap_provider_timeout_seconds, 5.0),
            )
            live_quote_fetcher = fetcher.fetch_swap_input_sompi
        mock = MockSwapProvider(
            network=settings.kaspa_network,
            rate=rate,
            spread_bps=settings.swap_mock_spread_bps,
            live_quote_fetcher=live_quote_fetcher,
        )
        return StablecoinSettlementRouter(settings=settings, providers=[mock], oracle=GatewayRateOracleFeed(rate))
    providers: list[SwapProvider] = []
    if settings.changenow_api_key is not None:
        providers.append(
            ChangeNowV2Provider(
                api_key=settings.changenow_api_key.get_secret_value(),
                base_url=settings.changenow_base_url,
                http_client=http_client,
                timeout_seconds=settings.swap_provider_timeout_seconds,
            )
        )
    if settings.changelly_api_key is not None and settings.changelly_api_secret is not None:
        secret = settings.changelly_api_secret.get_secret_value()
        providers.append(
            ChangellyV2Provider(
                api_key=settings.changelly_api_key.get_secret_value(),
                signer=RsaSha256Signer(secret),
                http_client=http_client,
                base_url=settings.changelly_base_url,
                timeout_seconds=settings.swap_provider_timeout_seconds,
                secrets_to_redact=(secret,),
            )
        )
    return StablecoinSettlementRouter(
        settings=settings, providers=providers, oracle=MultiSourceOracleFeed(settings, http_client)
    )
