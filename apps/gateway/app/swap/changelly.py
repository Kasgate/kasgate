"""`ChangellyV2Provider` (fallback): Changelly API v2 JSON-RPC, fixed-rate for an exact payout amount.

* Quote: `getFixRateForAmount` with `amountTo = S` (rate id, amountFrom, minFrom / maxFrom, expiredAt).
* Order: `createFixTransaction` with the rate id, the merchant payout `address`, `amountTo` and the buyer-owned
  `refundAddress`.
* Status: `getStatus` + `getTransactions` (`payinHash` / `payoutHash`).

Every request is signed: `X-Api-Key` is the account's API key and `X-Api-Signature` the base64 RSA-SHA256 (PKCS#1
v1.5) signature of the exact JSON body with the account's private key (PEM, or hex DER as Changelly issues it). The
signer and the HTTP client are injectable for tests. 0% partner commission: no extra fee / markup is ever requested.
Keys are never logged and are redacted from every error; without credentials the provider refuses to run.
"""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Protocol

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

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
    PROVIDER_CHANGELLY,
    ProviderQuote,
    StablecoinRail,
    SwapOrderResult,
    SwapProviderUnavailableError,
    SwapQuoteError,
    kas_to_sompi_ceil,
)

FROM_TICKER: Final = "kas"
RAIL_TICKERS: Final[dict[StablecoinRail, str]] = {
    StablecoinRail.BASE_USDC: "usdcbase",
    StablecoinRail.BASE_USDT: "usdtbase",
    StablecoinRail.BNB_USDT: "usdtbsc",
    StablecoinRail.SOLANA_USDT: "usdtsol",
    StablecoinRail.TRON_USDT: "usdtrx",
}
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
NO_MAX_KAS: Final = Decimal("1000000000")
DEFAULT_QUOTE_TTL: Final = timedelta(minutes=10)


class RequestSigner(Protocol):
    def sign(self, body: bytes) -> str: ...


class RsaSha256Signer:
    """Base64 RSA-SHA256 (PKCS#1 v1.5) over the request body, as Changelly v2 requires."""

    def __init__(self, private_key: str) -> None:
        raw = private_key.strip()
        try:
            if raw.startswith("-----BEGIN"):
                key = serialization.load_pem_private_key(raw.encode("ascii"), password=None)
            else:
                key = serialization.load_der_private_key(bytes.fromhex(raw), password=None)
        except (ValueError, TypeError):
            raise SwapProviderUnavailableError("CHANGELLY_API_SECRET is not a valid RSA private key") from None
        if not isinstance(key, rsa.RSAPrivateKey):
            raise SwapProviderUnavailableError("CHANGELLY_API_SECRET must be an RSA private key")
        self._key = key

    def __repr__(self) -> str:
        return "RsaSha256Signer(<redacted>)"

    def sign(self, body: bytes) -> str:
        return base64.b64encode(self._key.sign(body, padding.PKCS1v15(), hashes.SHA256())).decode("ascii")


def _rail_for(ticker: object) -> StablecoinRail:
    for rail, value in RAIL_TICKERS.items():
        if str(ticker).lower() == value:
            return rail
    raise SwapQuoteError("Changelly transaction is not on a supported stablecoin rail")


class ChangellyV2Provider:
    name: str = PROVIDER_CHANGELLY
    supported_rails: frozenset[StablecoinRail] = frozenset(RAIL_TICKERS)

    def __init__(
        self,
        *,
        api_key: str,
        signer: RequestSigner,
        http_client: httpx.AsyncClient,
        base_url: str = "https://api.changelly.com/v2",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        secrets_to_redact: tuple[str, ...] = (),
    ) -> None:
        if not api_key.strip():
            raise SwapProviderUnavailableError("CHANGELLY_API_KEY is not configured; the Changelly provider is off")
        self._api_key = api_key.strip()
        self._signer = signer
        self._http = http_client
        self._base = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._redact = (self._api_key, *secrets_to_redact)

    def __repr__(self) -> str:
        return f"ChangellyV2Provider(base_url={self._base!r})"

    async def _call(self, method: str, params: dict[str, Any] | list[dict[str, Any]]) -> Any:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}, separators=(",", ":")
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Api-Key": self._api_key,
            "X-Api-Signature": self._signer.sign(body),
        }
        try:
            response = await self._http.post(self._base, content=body, headers=headers, timeout=self._timeout)
        except httpx.TimeoutException:
            raise SwapProviderUnavailableError(f"Changelly {method} timed out") from None
        except httpx.HTTPError as exc:
            raise SwapProviderUnavailableError(f"Changelly {method} request failed: {type(exc).__name__}") from None
        if response.status_code >= 500 or response.status_code == 429:
            raise SwapProviderUnavailableError(f"Changelly {method} answered HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise SwapQuoteError(f"Changelly {method} returned a non-JSON body") from None
        if not isinstance(payload, dict):
            raise SwapQuoteError(f"Changelly {method} returned a non-object body")
        error = payload.get("error")
        if error is not None or response.status_code >= 400:
            message = error.get("message") if isinstance(error, dict) else error
            raise SwapQuoteError(
                f"Changelly {method} failed (HTTP {response.status_code}): "
                + redact(str(message or "no detail"), *self._redact)
            )
        if "result" not in payload:
            raise SwapQuoteError(f"Changelly {method} returned no result")
        return payload["result"]

    async def get_fixed_quote(self, *, rail: StablecoinRail, merchant_payout_usd: Decimal) -> ProviderQuote:
        result = await self._call(
            "getFixRateForAmount",
            [{"from": FROM_TICKER, "to": RAIL_TICKERS[rail], "amountTo": format(merchant_payout_usd, "f")}],
        )
        entry = result[0] if isinstance(result, list) and result else result
        if not isinstance(entry, dict):
            raise SwapQuoteError("Changelly getFixRateForAmount returned no quote")
        if positive_decimal(entry.get("amountTo"), "amountTo") != merchant_payout_usd:
            raise SwapQuoteError("Changelly fixed quote does not deliver the exact merchant payout")
        now = datetime.now(UTC)
        return ProviderQuote(
            provider=self.name,
            rail=rail,
            merchant_payout_usd=merchant_payout_usd,
            swap_input_sompi=kas_to_sompi_ceil(positive_decimal(entry.get("amountFrom"), "amountFrom")),
            rate_id=required_str(entry, "id", max_length=MAX_RATE_ID_CHARS),
            valid_until=parse_time(entry.get("expiredAt"), now + DEFAULT_QUOTE_TTL),
            min_amount_kas=optional_decimal(entry.get("minFrom"), "minFrom", Decimal(0)),
            max_amount_kas=optional_decimal(entry.get("maxFrom"), "maxFrom", NO_MAX_KAS),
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
        data = await self._call(
            "createFixTransaction",
            {
                "from": FROM_TICKER,
                "to": RAIL_TICKERS[rail],
                "rateId": rate_id,
                "address": payout_address,
                "amountTo": format(merchant_payout_usd, "f"),
                "refundAddress": refund_address,
            },
        )
        if not isinstance(data, dict):
            raise SwapQuoteError("Changelly createFixTransaction returned no transaction")
        if str(data.get("payoutAddress", payout_address)) != payout_address:
            raise SwapQuoteError("Changelly order pays a different address than the merchant payout address")
        if str(data.get("refundAddress", refund_address)).lower() != refund_address.lower():
            raise SwapQuoteError("Changelly order carries a different refund address than the buyer's")
        if positive_decimal(data.get("amountExpectedTo"), "amountExpectedTo") != merchant_payout_usd:
            raise SwapQuoteError("Changelly order does not deliver the exact merchant payout")
        raw = data.get("status", "new")
        return SwapOrderResult(
            provider=self.name,
            swap_order_id=required_str(data, "id"),
            rail=rail,
            deposit_address=required_str(data, "payinAddress"),
            deposit_amount_sompi=kas_to_sompi_ceil(
                positive_decimal(data.get("amountExpectedFrom"), "amountExpectedFrom")
            ),
            expected_payout_amount=merchant_payout_usd,
            payout_address=payout_address,
            refund_address=refund_address,
            rate_id=rate_id,
            valid_until=parse_time(data.get("payTill"), datetime.now(UTC) + DEFAULT_QUOTE_TTL),
            status=map_status(raw),
            raw_status=str(raw)[:32],
        )

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        raw_status = await self._call("getStatus", {"id": swap_order_id})
        status = map_status(raw_status)
        transactions = await self._call("getTransactions", {"id": swap_order_id, "limit": 1})
        entry = transactions[0] if isinstance(transactions, list) and transactions else None
        if not isinstance(entry, dict) or str(entry.get("id")) != swap_order_id:
            raise SwapQuoteError("Changelly getTransactions did not return this order")
        return SwapOrderResult(
            provider=self.name,
            swap_order_id=swap_order_id,
            rail=_rail_for(entry.get("currencyTo")),
            deposit_address=required_str(entry, "payinAddress"),
            deposit_amount_sompi=kas_to_sompi_ceil(
                positive_decimal(entry.get("amountExpectedFrom"), "amountExpectedFrom")
            ),
            expected_payout_amount=positive_decimal(entry.get("amountExpectedTo"), "amountExpectedTo"),
            payout_address=required_str(entry, "payoutAddress"),
            refund_address=str(entry.get("refundAddress") or ""),
            rate_id=str(entry.get("rateId") or ""),
            valid_until=parse_time(entry.get("payTill"), datetime.now(UTC)),
            status=status,
            swap_tx_hash=optional_hash(entry.get("payinHash")),
            merchant_stablecoin_tx_hash=optional_hash(entry.get("payoutHash")),
            raw_status=str(raw_status)[:32],
        )
