"""Fiat exchange rates for checkout prices in a merchant's local currency.

Rates come from the European Central Bank daily euro reference rates (internal only; the source is never named in
a public field, document, error or OpenAPI text). The table is cached in Redis. A table whose publication date is
older than FX_MAX_AGE_DAYS is stale and a price that needs it is refused with 503 fx_rate_unavailable.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Final

import httpx
from defusedxml import ElementTree as DefusedElementTree
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.pay_checkout import PayApiError

logger = logging.getLogger(__name__)

FILING_CURRENCIES: Final = (
    "USD",
    "EUR",
    "GBP",
    "CAD",
    "AUD",
    "JPY",
    "CHF",
    "NZD",
    "SGD",
    "HKD",
    "SEK",
    "NOK",
    "DKK",
    "RON",
)
ZERO_DECIMAL_CURRENCIES: Final = frozenset({"JPY"})
ECB_DAILY_URL: Final = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
FX_CACHE_KEY: Final = "kasgate:fx:reference:daily"
# The reference rates are published on business days only. Seven days covers a weekend plus a run of public
# holidays (for example the year-end break) without quoting from a table that stopped updating.
FX_MAX_AGE_DAYS: Final = 7
# Re-fetch a cached table after this long; a failed re-fetch keeps using the cached table while it is fresh.
FX_REFRESH_SECONDS: Final = 6 * 3600
FX_CACHE_TTL_SECONDS: Final = 30 * 24 * 3600
FX_TIMEOUT_SECONDS: Final = 5.0
_RATE_QUANTUM: Final = Decimal("0.00000001")
_CENT: Final = Decimal("0.01")


def fx_unavailable() -> PayApiError:
    return PayApiError(
        503,
        "fx_rate_unavailable",
        "the exchange rate for this currency is unavailable or out of date; retry later or price in USD",
    )


def normalize_currency(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip().upper()
    return value if value in FILING_CURRENCIES else None


def currency_decimals(currency: str) -> int:
    return 0 if currency in ZERO_DECIMAL_CURRENCIES else 2


def parse_fiat_amount(raw: str, currency: str, name: str = "fiat_amount") -> Decimal:
    """A positive decimal string with no more fraction digits than the currency has (JPY: none)."""
    decimals = currency_decimals(currency)
    pattern = r"[0-9]{1,12}" if decimals == 0 else r"[0-9]{1,12}(\.[0-9]{1,2})?"
    if not isinstance(raw, str) or re.fullmatch(pattern, raw) is None:
        places = "no decimal places" if decimals == 0 else "at most 2 decimal places"
        raise PayApiError(422, "invalid_amount", f"{name} must be a decimal string with {places} for {currency}")
    amount = Decimal(raw)
    if amount <= 0:
        raise PayApiError(422, "invalid_amount", f"{name} must be greater than 0")
    return amount


def fiat_str(amount: Decimal, currency: str) -> str:
    quantum = Decimal(1) if currency in ZERO_DECIMAL_CURRENCIES else _CENT
    return format(Decimal(amount).quantize(quantum, rounding=ROUND_HALF_UP), "f")


def usd_per_unit(rates_per_eur: dict[str, Decimal], currency: str) -> Decimal:
    """USD value of one unit of "currency", from a table quoted per EUR."""
    if currency == "USD":
        return Decimal(1)
    usd = rates_per_eur["USD"]
    per_eur = Decimal(1) if currency == "EUR" else rates_per_eur[currency]
    with localcontext() as context:
        context.prec = 40
        return (usd / per_eur).quantize(_RATE_QUANTUM, rounding=ROUND_HALF_UP)


def fiat_to_usd(amount: Decimal, usd_rate: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 40
        return (Decimal(amount) * Decimal(usd_rate)).quantize(_CENT, rounding=ROUND_HALF_UP)


def kas_per_fiat_unit_inverse(kas_usd_rate: Decimal, usd_rate: Decimal) -> Decimal:
    """Filing currency per KAS = (USD per KAS) / (USD per unit of the filing currency)."""
    with localcontext() as context:
        context.prec = 40
        return (Decimal(kas_usd_rate) / Decimal(usd_rate)).quantize(_RATE_QUANTUM, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FxTable:
    published: date
    rates_per_eur: dict[str, Decimal]
    fetched_at: datetime

    def fresh(self, today: date) -> bool:
        return (today - self.published).days <= FX_MAX_AGE_DAYS


def parse_ecb_xml(payload: bytes) -> tuple[date, dict[str, Decimal]]:
    root = DefusedElementTree.fromstring(payload)
    published: date | None = None
    rates: dict[str, Decimal] = {}
    for element in root.iter():
        stamp = element.attrib.get("time")
        if stamp and published is None:
            published = date.fromisoformat(stamp)
        currency = element.attrib.get("currency")
        rate = element.attrib.get("rate")
        if currency and rate:
            try:
                value = Decimal(rate)
            except InvalidOperation:
                continue
            if value > 0:
                rates[currency.upper()] = value
    if published is None or "USD" not in rates:
        raise ValueError("reference rate table is incomplete")
    return published, rates


def _encode(table: FxTable) -> str:
    return json.dumps(
        {
            "published": table.published.isoformat(),
            "fetched_at": table.fetched_at.isoformat(),
            "rates": {key: format(value, "f") for key, value in table.rates_per_eur.items()},
        }
    )


def _decode(raw: str) -> FxTable | None:
    try:
        data = json.loads(raw)
        return FxTable(
            published=date.fromisoformat(data["published"]),
            fetched_at=datetime.fromisoformat(data["fetched_at"]),
            rates_per_eur={key: Decimal(value) for key, value in data["rates"].items()},
        )
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return None


async def _fetch(client: httpx.AsyncClient | None) -> FxTable | None:
    own = client is None
    http = client or httpx.AsyncClient(timeout=FX_TIMEOUT_SECONDS)
    try:
        response = await http.get(ECB_DAILY_URL, timeout=FX_TIMEOUT_SECONDS)
        if response.status_code != 200:
            return None
        published, rates = parse_ecb_xml(response.content)
        return FxTable(published=published, rates_per_eur=rates, fetched_at=datetime.now(UTC))
    except (httpx.HTTPError, ValueError, DefusedElementTree.ParseError):
        logger.warning("could not fetch the fiat reference rates")
        return None
    finally:
        if own:
            await http.aclose()


async def load_fx_table(redis: Redis, client: httpx.AsyncClient | None, *, now: datetime | None = None) -> FxTable:
    """The cached reference table, refreshed when old; raises 503 fx_rate_unavailable when no fresh table exists."""
    moment = now or datetime.now(UTC)
    cached: FxTable | None = None
    try:
        raw = await redis.get(FX_CACHE_KEY)
    except RedisError:
        raw = None
    if raw is not None:
        cached = _decode(raw.decode() if isinstance(raw, bytes) else str(raw))
    if cached is not None and moment - cached.fetched_at < timedelta(seconds=FX_REFRESH_SECONDS):
        if cached.fresh(moment.date()):
            return cached
        raise fx_unavailable()
    fetched = await _fetch(client)
    if fetched is not None:
        with contextlib.suppress(RedisError):
            await redis.set(FX_CACHE_KEY, _encode(fetched), ex=FX_CACHE_TTL_SECONDS)
        if fetched.fresh(moment.date()):
            return fetched
        raise fx_unavailable()
    if cached is not None and cached.fresh(moment.date()):
        return cached
    raise fx_unavailable()


async def usd_rate_for(redis: Redis, client: httpx.AsyncClient | None, currency: str) -> Decimal:
    if currency == "USD":
        return Decimal(1)
    table = await load_fx_table(redis, client)
    if currency != "EUR" and currency not in table.rates_per_eur:
        raise fx_unavailable()
    return usd_per_unit(table.rates_per_eur, currency)


async def filing_rate(
    redis: Redis, client: httpx.AsyncClient | None, kas_usd_rate: Decimal | None, filing_currency: str
) -> Decimal | None:
    """Filing currency per KAS, or None when the KAS/USD rate or the FX rate is missing."""
    if kas_usd_rate is None:
        return None
    try:
        usd_rate = await usd_rate_for(redis, client, filing_currency)
    except PayApiError:
        return None
    return kas_per_fiat_unit_inverse(Decimal(kas_usd_rate), usd_rate)


def http_client_of(state: Any) -> httpx.AsyncClient | None:
    client = getattr(state, "http_client", None)
    return client if isinstance(client, httpx.AsyncClient) else None
