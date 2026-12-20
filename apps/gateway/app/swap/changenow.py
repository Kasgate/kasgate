"""`ChangeNowV2Provider` (primary): ChangeNOW API v2, fixed-rate REVERSE flow (the merchant receives exactly S).

* Quote: `GET /exchange/estimated-amount` with `flow=fixed-rate`, `type=reverse`, `toAmount=S`, `useRateId=true`
  (KAS on kas -> USDC on base / USDT on trx), plus `GET /exchange/range` for the provider's min/max KAS.
* Order: `POST /exchange` with the same flow/type, the quote's `rateId`, the merchant payout `address` and the
  buyer-owned `refundAddress` (never the treasury: the router validates it first).
* Status: `GET /exchange/by-id` (`payinHash` -> swap_tx_hash, `payoutHash` -> merchant_stablecoin_tx_hash).

KasGate takes 0% partner commission: no partner markup is requested and `partner_commission_bps` is always 0 (the
KasGate revenue is ONLY Output 2 of the buyer's transaction). The API key (`x-changenow-api-key`) is sent as a header
only, is never logged and is redacted from every error. Without CHANGENOW_API_KEY the provider refuses to run.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import httpx

from app.swap.http_common import (
    MAX_RATE_ID_CHARS,
    map_status,
    optional_decimal,
    optional_hash,
    parse_time,
    positive_decimal,
    redact,
    required_str,
)
from app.swap.types import (
    PROVIDER_CHANGENOW,
    ProviderQuote,
    StablecoinRail,
    SwapOrderResult,
    SwapProviderUnavailableError,
    SwapQuoteError,
    kas_to_sompi_ceil,
)

API_KEY_HEADER: Final = "x-changenow-api-key"
FROM_CURRENCY: Final = "kas"
FROM_NETWORK: Final = "kas"
# rail -> (toCurrency, toNetwork) in ChangeNOW v2 notation (legacy tickers: usdcbase / usdttrc20).
RAIL_TICKERS: Final[dict[StablecoinRail, tuple[str, str]]] = {
    StablecoinRail.BASE_USDC: ("usdc", "base"),
    StablecoinRail.BASE_USDT: ("usdt", "base"),
    StablecoinRail.BNB_USDT: ("usdt", "bsc"),
    StablecoinRail.SOLANA_USDT: ("usdt", "sol"),
    StablecoinRail.TRON_USDT: ("usdt", "trx"),
}
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
NO_MAX_KAS: Final = Decimal("1000000000")
DEFAULT_QUOTE_TTL: Final = timedelta(minutes=10)


def _rail_for(currency: object, network: object) -> StablecoinRail:
    for rail, (ticker, net) in RAIL_TICKERS.items():
        if str(currency).lower() == ticker and str(network).lower() == net:
            return rail
    raise SwapQuoteError("ChangeNOW order is not on a supported stablecoin rail")


class ChangeNowV2Provider:
    name: str = PROVIDER_CHANGENOW
    supported_rails: frozenset[StablecoinRail] = frozenset(RAIL_TICKERS)

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.changenow.io/v2",
        http_client: httpx.AsyncClient,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not api_key.strip():
            raise SwapProviderUnavailableError("CHANGENOW_API_KEY is not configured; the ChangeNOW provider is off")
        self._api_key = api_key.strip()
        self._base = base_url.rstrip("/")
        self._http = http_client
        self._timeout = timeout_seconds

    def __repr__(self) -> str:
        return f"ChangeNowV2Provider(base_url={self._base!r})"

    async def _request(
        self, method: str, path: str, *, params: dict[str, str] | None = None, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {API_KEY_HEADER: self._api_key, "Accept": "application/json"}
        try:
            response = await self._http.request(
                method, f"{self._base}{path}", params=params, json=body, headers=headers, timeout=self._timeout
            )
        except httpx.TimeoutException:
            raise SwapProviderUnavailableError(f"ChangeNOW {path} timed out") from None
        except httpx.HTTPError as exc:
            raise SwapProviderUnavailableError(
                f"ChangeNOW {path} request failed: {redact(type(exc).__name__, self._api_key)}"
            ) from None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 500 or response.status_code == 429:
            raise SwapProviderUnavailableError(f"ChangeNOW {path} answered HTTP {response.status_code}")
        if response.status_code >= 400:
            detail = payload.get("message") or payload.get("error") if isinstance(payload, dict) else None
            raise SwapQuoteError(
                f"ChangeNOW {path} rejected the request (HTTP {response.status_code}): "
                + redact(str(detail or "no detail"), self._api_key)
            )
        if not isinstance(payload, dict):
            raise SwapQuoteError(f"ChangeNOW {path} returned a non-object body")
        return payload

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        to_currency, to_network = RAIL_TICKERS[rail]
        pair = {
            "fromCurrency": FROM_CURRENCY,
            "toCurrency": to_currency,
            "fromNetwork": FROM_NETWORK,
            "toNetwork": to_network,
            "flow": "fixed-rate",
        }
        estimate = await self._request(
            "GET",
            "/exchange/estimated-amount",
            params={**pair, "type": "reverse", "toAmount": format(merchant_payout_usd, "f"), "useRateId": "true"},
        )
        bounds = await self._request("GET", "/exchange/range", params=pair)
        to_amount = positive_decimal(estimate.get("toAmount"), "toAmount")
        if to_amount != merchant_payout_usd:
            raise SwapQuoteError("ChangeNOW reverse quote does not deliver the exact merchant payout")
        from_amount = positive_decimal(estimate.get("fromAmount"), "fromAmount")
        now = datetime.now(UTC)
        return ProviderQuote(
            provider=self.name,
            rail=rail,
            merchant_payout_usd=merchant_payout_usd,
            swap_input_sompi=kas_to_sompi_ceil(from_amount),
            rate_id=required_str(estimate, "rateId", max_length=MAX_RATE_ID_CHARS),
            valid_until=parse_time(estimate.get("validUntil"), now + DEFAULT_QUOTE_TTL),
            min_amount_kas=optional_decimal(bounds.get("minAmount"), "minAmount", Decimal(0)),
            max_amount_kas=optional_decimal(bounds.get("maxAmount"), "maxAmount", NO_MAX_KAS),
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
        to_currency, to_network = RAIL_TICKERS[rail]
        body = {
            "fromCurrency": FROM_CURRENCY,
            "fromNetwork": FROM_NETWORK,
            "toCurrency": to_currency,
            "toNetwork": to_network,
            "fromAmount": "",
            "toAmount": format(merchant_payout_usd, "f"),
            "address": payout_address,
            "refundAddress": refund_address,
            "flow": "fixed-rate",
            "type": "reverse",
            "rateId": rate_id,
        }
        data = await self._request("POST", "/exchange", body=body)
        if str(data.get("payoutAddress", payout_address)) != payout_address:
            raise SwapQuoteError("ChangeNOW order pays a different address than the merchant payout address")
        if str(data.get("refundAddress", refund_address)).lower() != refund_address.lower():
            raise SwapQuoteError("ChangeNOW order carries a different refund address than the buyer's")
        if positive_decimal(data.get("toAmount"), "toAmount") != merchant_payout_usd:
            raise SwapQuoteError("ChangeNOW order does not deliver the exact merchant payout")
        return SwapOrderResult(
            provider=self.name,
            swap_order_id=required_str(data, "id"),
            rail=rail,
            deposit_address=required_str(data, "payinAddress"),
            deposit_amount_sompi=kas_to_sompi_ceil(positive_decimal(data.get("fromAmount"), "fromAmount")),
            expected_payout_amount=merchant_payout_usd,
            payout_address=payout_address,
            refund_address=refund_address,
            rate_id=rate_id,
            valid_until=parse_time(data.get("validUntil"), datetime.now(UTC) + DEFAULT_QUOTE_TTL),
            status=map_status(data.get("status", "new")),
            raw_status=str(data.get("status", "new"))[:32],
        )

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        data = await self._request("GET", "/exchange/by-id", params={"id": swap_order_id})
        if str(data.get("id")) != swap_order_id:
            raise SwapQuoteError("ChangeNOW status answered for a different order id")
        raw = data.get("status")
        expected_from = data.get("amountFrom") or data.get("expectedAmountFrom")
        return SwapOrderResult(
            provider=self.name,
            swap_order_id=swap_order_id,
            rail=_rail_for(data.get("toCurrency"), data.get("toNetwork")),
            deposit_address=required_str(data, "payinAddress"),
            deposit_amount_sompi=kas_to_sompi_ceil(positive_decimal(expected_from, "expectedAmountFrom")),
            expected_payout_amount=positive_decimal(
                data.get("expectedAmountTo") or data.get("amountTo"), "expectedAmountTo"
            ),
            payout_address=required_str(data, "payoutAddress"),
            refund_address=str(data.get("refundAddress") or ""),
            rate_id=str(data.get("rateId") or ""),
            valid_until=parse_time(data.get("validUntil"), datetime.now(UTC)),
            status=map_status(raw),
            swap_tx_hash=optional_hash(data.get("payinHash")),
            merchant_stablecoin_tx_hash=optional_hash(data.get("payoutHash")),
            raw_status=str(raw)[:32],
        )
