"""Service layer for external invoice swaps (/v1/invoice-swaps).

Handles rail and address validation, strict fixed-output quote and order binding, shared daily volume
caps, sanctions screening, Redis rate limits, Kaspa deposit and destination payout verification,
refund tracking, and opt-in public domain outreach leads.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from kaspa import PrivateKey
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.invoice_swaps_schemas import (
    InvoiceSwapAmountLimitDetail,
    InvoiceSwapAsset,
    InvoiceSwapChain,
    InvoiceSwapConfigResponse,
    InvoiceSwapLimitsInfo,
    InvoiceSwapPaymentCreateRequest,
    InvoiceSwapPaymentResponse,
    InvoiceSwapQuoteRequest,
    InvoiceSwapQuoteResponse,
    InvoiceSwapRailInfo,
    InvoiceSwapStatus,
)
from app.models import (
    Endpoint,
    ExternalInvoiceEvent,
    ExternalInvoicePayment,
    ExternalInvoiceQuote,
    MerchantOutreachLead,
    OutreachSuppression,
)
from app.security import encrypt_headers
from app.swap.addresses import validate_payout_address, validate_refund_address
from app.swap.caps import check_single_checkout, enforce_invoice_swap_caps
from app.swap.destination import (
    RAIL_TOKEN_CONTRACTS,
    RAIL_TOKEN_DECIMALS,
    DestinationOutcome,
    RailDestinationVerifier,
)
from app.swap.http_common import MAX_RATE_ID_CHARS, optional_hash, positive_decimal, required_str
from app.swap.oracle import OracleBoundsValidator
from app.swap.router import spread_bps
from app.swap.runtime import primary_live_swap_credentials
from app.swap.types import (
    ACTIVE_RAILS,
    SOMPI_PER_KAS,
    OracleQuote,
    StablecoinRail,
    SwapCapExceededError,
    SwapError,
    kas_to_sompi_ceil,
    sompi_to_kas,
)
from app.swap.verifier import NodeBuyerTxVerifier

logger = logging.getLogger("kasgate.invoice_swaps")

MIN_INVOICE_TTL_SECONDS: Final = 240
MAX_QUOTE_TTL_SECONDS: Final = 900
SEND_CLOSE_BUFFER_SECONDS: Final = 60
UNPAID_GRACE_SECONDS: Final = 300
DELAYED_THRESHOLD_SECONDS: Final = 600
STUCK_ALERT_SECONDS: Final = 1800
MONITOR_WINDOW_DAYS: Final = 30
MOCK_MIN_KAS: Final = Decimal("5")
# The invoice amount must be strictly greater than this lower bound.
MIN_INVOICE_PAYMENT_USD: Final = Decimal("0")
MOCK_QUOTE_TTL_SECONDS: Final = 600
MIN_SECRET_LENGTH: Final = 32
MAX_SECRET_LENGTH: Final = 256
MAX_IDEMPOTENCY_KEY_LENGTH: Final = 128

VALID_TEST_SCENARIOS: Final[frozenset[str]] = frozenset(
    {"success", "expired", "underpaid", "overpaid", "refunded", "stuck", "compliance", "late_delivery"}
)

RAIL_MAP: Final[dict[tuple[str, str], StablecoinRail]] = {
    ("base", "USDC"): StablecoinRail.BASE_USDC,
    ("base", "USDT"): StablecoinRail.BASE_USDT,
    ("bnb", "USDT"): StablecoinRail.BNB_USDT,
    ("solana", "USDT"): StablecoinRail.SOLANA_USDT,
}

RAIL_META: Final[dict[StablecoinRail, tuple[InvoiceSwapChain, InvoiceSwapAsset, int, bool]]] = {
    StablecoinRail.BASE_USDC: ("base", "USDC", RAIL_TOKEN_DECIMALS[StablecoinRail.BASE_USDC], True),
    StablecoinRail.BASE_USDT: ("base", "USDT", RAIL_TOKEN_DECIMALS[StablecoinRail.BASE_USDT], False),
    StablecoinRail.BNB_USDT: ("bnb", "USDT", RAIL_TOKEN_DECIMALS[StablecoinRail.BNB_USDT], False),
    StablecoinRail.SOLANA_USDT: ("solana", "USDT", RAIL_TOKEN_DECIMALS[StablecoinRail.SOLANA_USDT], False),
}

# Partner ticker/network mapping for the four active stablecoin rails only.
_PARTNER_RAIL_TICKERS: Final[dict[StablecoinRail, tuple[str, str]]] = {
    StablecoinRail.BASE_USDC: ("usdc", "base"),
    StablecoinRail.BASE_USDT: ("usdt", "base"),
    StablecoinRail.BNB_USDT: ("usdt", "bsc"),
    StablecoinRail.SOLANA_USDT: ("usdt", "sol"),
}

_FORBIDDEN_RECIPIENTS: Final[frozenset[str]] = frozenset(
    {
        *(addr.lower() for addr in RAIL_TOKEN_CONTRACTS.values()),
        "0x0000000000000000000000000000000000000000",
        "0x000000000000000000000000000000000000dead",
        "11111111111111111111111111111111",
    }
)

_PARTNER_HOLD_STATUSES: Final[frozenset[str]] = frozenset({"hold", "verifying"})
_PARTNER_STATUS_TO_STATE: Final[dict[str, InvoiceSwapStatus]] = {
    "new": "awaiting_payment",
    "waiting": "awaiting_payment",
    "confirming": "confirming",
    "exchanging": "exchanging",
    "sending": "sending",
    "finished": "sending",  # Requires verified destination proof before "delivered".
    "failed": "refund_pending",
    "refunded": "refund_pending",  # Requires verified KAS refund tx before "refunded".
    "overdue": "expired",
    "expired": "expired",
    "hold": "needs_review",
    "verifying": "needs_review",
}

_DOMAIN_LABEL_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PRIVATE_TLDS: Final[frozenset[str]] = frozenset(
    {"local", "localhost", "internal", "intranet", "corp", "home", "lan", "test", "example", "invalid"}
)
_HEX64_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")


class InvoiceSwapError(Exception):
    """Structured API error for /v1/invoice-swaps with no raw partner details."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        *,
        retry_after: int | None = None,
        detail: InvoiceSwapAmountLimitDetail | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after
        self.detail = detail


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _keyed_fingerprint(settings: Settings, *parts: str) -> str:
    key = settings.encryption_key.encode("utf-8")
    payload = "|".join(parts).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _kaspa_prefix(network: str) -> str:
    return "kaspatest" if network == "kaspa:testnet-10" else "kaspa"


def _simulated_deposit_address(seed: str, network: str) -> str:
    digest = hashlib.sha256(f"kasgate:invoice-swap:deposit:{seed}".encode()).hexdigest()
    net = "testnet" if network == "kaspa:testnet-10" else "mainnet"
    return str(PrivateKey(digest).to_address(net).to_string())


def _format_kas(sompi: int) -> str:
    text = format(sompi_to_kas(sompi), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _week_monday(dt: datetime) -> date:
    d = dt.astimezone(UTC).date()
    return d - timedelta(days=d.weekday())


def build_config_response(settings: Settings) -> InvoiceSwapConfigResponse:
    rails = [
        InvoiceSwapRailInfo(
            rail=rail.value,
            chain=RAIL_META[rail][0],
            asset=RAIL_META[rail][1],
            decimals=RAIL_META[rail][2],
            x402_supported=RAIL_META[rail][3],
        )
        for rail in ACTIVE_RAILS
    ]
    return InvoiceSwapConfigResponse(
        enabled=settings.invoice_swaps_active,
        kill_switch_active=settings.invoice_swaps_kill_switch,
        simulated=settings.swap_provider_mode == "mock",
        network=settings.kaspa_network,
        rails=rails,
        limits=InvoiceSwapLimitsInfo(
            min_payment_usd=format(MIN_INVOICE_PAYMENT_USD, "f"),
            min_payment_usd_exclusive=True,
            max_payment_usd=format(settings.swap_beta_max_checkout_usd, "f"),
            min_deposit_kas=format(MOCK_MIN_KAS, "f") if settings.swap_provider_mode == "mock" else None,
            daily_recipient_cap_usd=format(settings.swap_beta_daily_merchant_cap_usd, "f"),
            daily_global_cap_usd=format(settings.swap_beta_daily_global_cap_usd, "f"),
            min_invoice_ttl_seconds=MIN_INVOICE_TTL_SECONDS,
            max_quote_ttl_seconds=MAX_QUOTE_TTL_SECONDS,
            send_close_buffer_seconds=SEND_CLOSE_BUFFER_SECONDS,
            platform_fee_bps=0,
        ),
    )


def _limit_text(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _amount_out_of_range(
    settings: Settings,
    reason: str | None = None,
    *,
    min_deposit_kas: Decimal | None = None,
    max_deposit_kas: Decimal | None = None,
    daily: bool = False,
) -> InvoiceSwapError:
    minimum = _limit_text(MIN_INVOICE_PAYMENT_USD)
    maximum = _limit_text(settings.swap_beta_max_checkout_usd)
    kas_minimum = min_deposit_kas
    if kas_minimum is None and settings.swap_provider_mode == "mock":
        kas_minimum = MOCK_MIN_KAS
    detail = InvoiceSwapAmountLimitDetail(
        min_payment_usd=minimum,
        min_payment_usd_exclusive=True,
        max_payment_usd=maximum,
        min_deposit_kas=_limit_text(kas_minimum) if kas_minimum is not None else None,
        max_deposit_kas=_limit_text(max_deposit_kas) if max_deposit_kas is not None else None,
        daily_recipient_cap_usd=_limit_text(settings.swap_beta_daily_merchant_cap_usd) if daily else None,
        daily_global_cap_usd=_limit_text(settings.swap_beta_daily_global_cap_usd) if daily else None,
    )
    parts: list[str] = []
    if reason:
        parts.append(reason)
    parts.append("The invoice amount must be greater than $" + minimum + " and no more than $" + maximum + ".")
    if kas_minimum is not None and max_deposit_kas is not None:
        parts.append(
            "The KAS deposit must be at least "
            + _limit_text(kas_minimum)
            + " KAS and no more than "
            + _limit_text(max_deposit_kas)
            + " KAS."
        )
    elif kas_minimum is not None:
        parts.append("The KAS deposit must be at least " + _limit_text(kas_minimum) + " KAS.")
    if daily:
        parts.append(
            "The daily limit is $"
            + str(detail.daily_recipient_cap_usd)
            + " per recipient and $"
            + str(detail.daily_global_cap_usd)
            + " overall."
        )
    return InvoiceSwapError("amount_out_of_range", " ".join(parts), 422, detail=detail)


def parse_rail_and_amount(
    *,
    chain: str,
    asset: str,
    amount_text: str,
    recipient_address: str,
    source: str,
    memo: str | None = None,
    destination_tag: str | None = None,
    call_data: str | None = None,
) -> tuple[StablecoinRail, InvoiceSwapChain, InvoiceSwapAsset, int, str, int, Decimal, str]:
    """Validate chain, asset, recipient, and exact decimal amount."""
    if memo or destination_tag or call_data:
        raise InvoiceSwapError(
            "unsupported_asset",
            "Invoices requiring memos, destination tags, or contract calls are not supported.",
            422,
        )
    chain_norm = chain.strip().lower()
    asset_norm = asset.strip().upper()
    rail = RAIL_MAP.get((chain_norm, asset_norm))
    if rail is None:
        raise InvoiceSwapError(
            "unsupported_asset",
            "Only USDC on Base and USDT on Base, BNB Smart Chain, and Solana are supported.",
            422,
        )
    if source == "x402" and rail is not StablecoinRail.BASE_USDC:
        raise InvoiceSwapError(
            "unsupported_asset",
            "x402 invoice payments are supported only for USDC on Base.",
            422,
        )
    try:
        validated_recipient = validate_payout_address(rail, recipient_address)
    except SwapError as exc:
        raise InvoiceSwapError("unsupported_asset", exc.message, 422) from None
    if validated_recipient.lower() in _FORBIDDEN_RECIPIENTS or validated_recipient in _FORBIDDEN_RECIPIENTS:
        raise InvoiceSwapError(
            "unsupported_asset",
            "Token contracts and burn addresses cannot be used as payment recipients.",
            422,
        )
    canonical_chain, canonical_asset, decimals, _ = RAIL_META[rail]
    raw_amount = amount_text.strip()
    try:
        parsed = Decimal(raw_amount)
    except InvalidOperation:
        raise InvoiceSwapError("amount_out_of_range", "Amount must be a positive decimal number.", 422) from None
    if not parsed.is_finite() or parsed <= MIN_INVOICE_PAYMENT_USD:
        raise InvoiceSwapError("amount_out_of_range", "Amount must be greater than zero.", 422)
    exponent = parsed.as_tuple().exponent
    if not isinstance(exponent, int) or -exponent > decimals:
        raise InvoiceSwapError(
            "amount_out_of_range",
            f"Amount exceeds the supported precision of {decimals} decimal places.",
            422,
        )
    scale = Decimal(10) ** decimals
    atomic_decimal = parsed * scale
    if atomic_decimal != int(atomic_decimal) or int(atomic_decimal) <= 0:
        raise InvoiceSwapError("amount_out_of_range", "Amount precision is invalid for this asset.", 422)
    amount_atomic = int(atomic_decimal)
    amount_usd = parsed.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    normalized_amount = format(parsed.normalize(), "f")
    if "." in normalized_amount:
        normalized_amount = normalized_amount.rstrip("0").rstrip(".")
    return (
        rail,
        canonical_chain,
        canonical_asset,
        decimals,
        normalized_amount,
        amount_atomic,
        amount_usd,
        validated_recipient,
    )


def normalize_public_store_domain(raw: str | None) -> str | None:
    """Validate and normalize a public store domain for opt-in outreach leads."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip().lower()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvoiceSwapError("invalid_request", "Store domain contains invalid characters.", 422)
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme not in {"http", "https"} or parts.username or parts.password or parts.port is not None:
            raise InvoiceSwapError("invalid_request", "Store domain must be a public website domain.", 422)
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise InvoiceSwapError("invalid_request", "Store domain must not include a path or query.", 422)
        host = (parts.hostname or "").rstrip(".")
    else:
        if any(ch in text for ch in ("/", "?", "#", "@", ":", " ")):
            raise InvoiceSwapError("invalid_request", "Store domain must be a bare public domain.", 422)
        host = text.rstrip(".")
    if not host or len(host) > 253 or "." not in host:
        raise InvoiceSwapError("invalid_request", "Store domain must be a valid public domain.", 422)
    try:
        ipaddress.ip_address(host)
        raise InvoiceSwapError("invalid_request", "IP addresses are not accepted as store domains.", 422)
    except ValueError:
        pass
    labels = host.split(".")
    if labels[-1] in _PRIVATE_TLDS or labels[-1].isdigit():
        raise InvoiceSwapError("invalid_request", "Store domain must be a public domain.", 422)
    if not all(_DOMAIN_LABEL_RE.fullmatch(label) for label in labels):
        raise InvoiceSwapError("invalid_request", "Store domain format is invalid.", 422)
    return host


@dataclass(frozen=True, slots=True)
class SanctionsResult:
    blocked: bool
    stale_or_missing: bool


class SanctionsScreener:
    """Loads a local deny list / sanctions file and enforces freshness on Mainnet."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def check_country(self, country_code: str | None) -> None:
        if not country_code:
            return
        blocked = {c.strip().upper() for c in self._settings.invoice_swaps_blocked_countries.split(",") if c.strip()}
        if country_code.strip().upper() in blocked:
            raise InvoiceSwapError("payment_unavailable", "This payment cannot be processed at this time.", 403)

    def _load_addresses(self, now: datetime) -> tuple[frozenset[str], bool]:
        path_str = (self._settings.invoice_swaps_sanctions_path or "").strip()
        is_mainnet = self._settings.kaspa_network == "kaspa:mainnet"
        if not path_str:
            return (frozenset(), is_mainnet)
        path = Path(path_str)
        if not path.is_file():
            return (frozenset(), True)
        try:
            raw = path.read_text(encoding="utf-8")
            stat_mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        except OSError:
            return (frozenset(), True)
        updated_at = stat_mtime
        entries: set[str] = set()
        if raw.lstrip().startswith("{") or raw.lstrip().startswith("["):
            try:
                parsed = json.loads(raw)
            except ValueError:
                return (frozenset(), True)
            if isinstance(parsed, dict):
                ts = parsed.get("updated_at")
                if isinstance(ts, str) and ts.strip():
                    try:
                        updated_at = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
                        if updated_at.tzinfo is None:
                            updated_at = updated_at.replace(tzinfo=UTC)
                    except ValueError:
                        return (frozenset(), True)
                addr_list = parsed.get("addresses", [])
                if isinstance(addr_list, list):
                    for item in addr_list:
                        if isinstance(item, str) and item.strip():
                            entries.add(item.strip())
                            entries.add(item.strip().lower())
            elif isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, str) and item.strip():
                        entries.add(item.strip())
                        entries.add(item.strip().lower())
        else:
            for line in raw.splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    entries.add(cleaned)
                    entries.add(cleaned.lower())
        max_age = timedelta(hours=self._settings.invoice_swaps_sanctions_max_age_hours)
        stale = (now - updated_at) > max_age
        return (frozenset(entries), stale)

    def screen_addresses(self, addresses: list[str], *, now: datetime, fail_closed_on_stale: bool = True) -> None:
        blocked_set, stale = self._load_addresses(now)
        if stale and fail_closed_on_stale:
            raise InvoiceSwapError("payment_unavailable", "This payment cannot be processed at this time.", 503)
        for address in addresses:
            cleaned = address.strip()
            if cleaned and (cleaned in blocked_set or cleaned.lower() in blocked_set):
                raise InvoiceSwapError("payment_unavailable", "This payment cannot be processed at this time.", 403)


async def enforce_redis_counter(
    redis: Redis | None,
    *,
    key: str,
    limit: int,
    window_seconds: int,
    fail_closed: bool,
) -> None:
    """Increment a fixed-window Redis counter; raise 429 rate_limited or 503 when Redis is unavailable."""
    if redis is None:
        if fail_closed:
            raise InvoiceSwapError("payment_unavailable", "Payments are temporarily unavailable.", 503)
        return
    try:
        count = int(await redis.incr(key))
        if count == 1:
            await redis.expire(key, window_seconds)
        ttl = int(await redis.ttl(key))
    except RedisError:
        if fail_closed:
            raise InvoiceSwapError("payment_unavailable", "Payments are temporarily unavailable.", 503) from None
        return
    if count > limit:
        retry = max(ttl, 1)
        raise InvoiceSwapError(
            "rate_limited",
            "Too many requests. Please wait before trying again.",
            429,
            retry_after=retry,
        )


@dataclass(frozen=True, slots=True)
class PartnerQuoteResult:
    provider: str
    rate_id: str
    deposit_amount_sompi: int
    valid_until: datetime
    min_amount_kas: Decimal
    max_amount_kas: Decimal


@dataclass(frozen=True, slots=True)
class PartnerOrderResult:
    provider: str
    provider_order_id: str
    deposit_address: str
    deposit_amount_sompi: int
    expected_output_decimal: Decimal
    payout_address: str
    refund_address: str
    valid_until: datetime
    partner_status: str


@dataclass(frozen=True, slots=True)
class PartnerStatusResult:
    partner_status: str
    mapped_status: InvoiceSwapStatus
    payin_hash: str | None = None
    payout_hash: str | None = None
    refund_hash: str | None = None
    refund_amount_sompi: int | None = None
    actual_output_decimal: Decimal | None = None


def _parse_strict_time(value: object) -> datetime:
    if isinstance(value, bool) or value is None:
        raise InvoiceSwapError("payment_unavailable", "Swap partner did not provide a quote expiry.", 503)
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(seconds, UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise InvoiceSwapError("payment_unavailable", "Swap partner returned an invalid expiry.", 503) from None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise InvoiceSwapError("payment_unavailable", "Swap partner did not provide a quote expiry.", 503)


class StrictInvoicePartnerClient:
    """Calls the primary live swap partner with strict rate, address, and expiry checks.

    Never falls back to any backup partner and never leaks raw partner errors.
    """

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http_client

    def _creds(self) -> tuple[str, str]:
        creds = primary_live_swap_credentials(self._settings)
        if creds is None:
            raise InvoiceSwapError("payment_unavailable", "Swap partner is not configured.", 503)
        return creds

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base_url, api_key = self._creds()
        try:
            response = await self._http.request(
                method,
                f"{base_url}{path}",
                params=params,
                json=body,
                headers={"x-api-key": api_key, "Accept": "application/json"},
                timeout=self._settings.swap_provider_timeout_seconds,
            )
        except httpx.HTTPError:
            logger.warning("invoice swap partner network error on %s %s", method, path)
            raise InvoiceSwapError("payment_unavailable", "Swap partner is temporarily unavailable.", 503) from None
        if response.status_code == 429:
            raise InvoiceSwapError("rate_limited", "Swap service is busy. Please try again shortly.", 429)
        if response.status_code >= 500:
            logger.warning("invoice swap partner server error %s on %s %s", response.status_code, method, path)
            raise InvoiceSwapError("payment_unavailable", "Swap partner is temporarily unavailable.", 503)
        if response.status_code >= 400:
            logger.warning("invoice swap partner rejected request %s on %s %s", response.status_code, method, path)
            raise InvoiceSwapError("payment_unavailable", "This swap could not be quoted or created.", 502)
        try:
            payload = response.json()
        except ValueError:
            raise InvoiceSwapError("payment_unavailable", "Swap partner returned an invalid response.", 502) from None
        if not isinstance(payload, dict):
            raise InvoiceSwapError("payment_unavailable", "Swap partner returned an invalid response.", 502)
        return payload

    async def get_quote(self, *, rail: StablecoinRail, output_amount: Decimal) -> PartnerQuoteResult:
        to_currency, to_network = _PARTNER_RAIL_TICKERS[rail]
        pair = {
            "fromCurrency": "kas",
            "toCurrency": to_currency,
            "fromNetwork": "kas",
            "toNetwork": to_network,
            "flow": "fixed-rate",
        }
        estimate = await self._request(
            "GET",
            "/exchange/estimated-amount",
            params={**pair, "type": "reverse", "toAmount": format(output_amount, "f"), "useRateId": "true"},
        )
        bounds = await self._request("GET", "/exchange/range", params=pair)
        try:
            quoted_to = positive_decimal(estimate.get("toAmount"), "toAmount")
            quoted_from = positive_decimal(estimate.get("fromAmount"), "fromAmount")
            rate_id = required_str(estimate, "rateId", max_length=MAX_RATE_ID_CHARS)
            min_kas = positive_decimal(bounds.get("minAmount"), "minAmount") if bounds.get("minAmount") else Decimal(0)
            max_kas = (
                positive_decimal(bounds.get("maxAmount"), "maxAmount")
                if bounds.get("maxAmount")
                else Decimal("1000000000")
            )
        except SwapError:
            raise InvoiceSwapError(
                "payment_unavailable", "Swap partner returned incomplete quote terms.", 502
            ) from None
        if quoted_to != output_amount:
            raise InvoiceSwapError("payment_unavailable", "Swap partner could not guarantee the exact amount.", 502)
        valid_until = _parse_strict_time(estimate.get("validUntil"))
        return PartnerQuoteResult(
            provider="live",
            rate_id=rate_id,
            deposit_amount_sompi=kas_to_sompi_ceil(quoted_from),
            valid_until=valid_until,
            min_amount_kas=min_kas,
            max_amount_kas=max_kas,
        )

    async def create_order(
        self,
        *,
        rail: StablecoinRail,
        output_amount: Decimal,
        payout_address: str,
        refund_address: str,
        rate_id: str,
    ) -> PartnerOrderResult:
        to_currency, to_network = _PARTNER_RAIL_TICKERS[rail]
        body = {
            "fromCurrency": "kas",
            "fromNetwork": "kas",
            "toCurrency": to_currency,
            "toNetwork": to_network,
            "fromAmount": "",
            "toAmount": format(output_amount, "f"),
            "address": payout_address,
            "refundAddress": refund_address,
            "flow": "fixed-rate",
            "type": "reverse",
            "rateId": rate_id,
        }
        data = await self._request("POST", "/exchange", body=body)
        try:
            order_id = required_str(data, "id")
            deposit_address = required_str(data, "payinAddress")
            returned_payout = required_str(data, "payoutAddress")
            returned_refund = required_str(data, "refundAddress")
            returned_to = positive_decimal(data.get("toAmount"), "toAmount")
            returned_from = positive_decimal(data.get("fromAmount"), "fromAmount")
        except SwapError:
            raise InvoiceSwapError(
                "payment_unavailable", "Swap partner returned incomplete order terms.", 502
            ) from None
        valid_until = _parse_strict_time(data.get("validUntil"))
        return PartnerOrderResult(
            provider="live",
            provider_order_id=order_id,
            deposit_address=deposit_address,
            deposit_amount_sompi=kas_to_sompi_ceil(returned_from),
            expected_output_decimal=returned_to,
            payout_address=returned_payout,
            refund_address=returned_refund,
            valid_until=valid_until,
            partner_status=str(data.get("status", "new"))[:32],
        )

    async def get_status(self, *, provider_order_id: str) -> PartnerStatusResult:
        data = await self._request("GET", "/exchange/by-id", params={"id": provider_order_id})
        if str(data.get("id")) != provider_order_id:
            raise InvoiceSwapError("payment_unavailable", "Swap partner status did not match this payment.", 502)
        raw_status = str(data.get("status") or "").strip().lower()[:32]
        if raw_status not in _PARTNER_STATUS_TO_STATE:
            raise InvoiceSwapError("payment_unavailable", "Swap partner returned an unrecognized status.", 502)
        mapped = _PARTNER_STATUS_TO_STATE[raw_status]
        refund_hash = optional_hash(data.get("refundHash") or data.get("refundTxHash"))
        refund_sompi: int | None = None
        raw_refund_amount = data.get("refundAmount")
        if raw_refund_amount not in (None, ""):
            try:
                refund_sompi = int((Decimal(str(raw_refund_amount)) * SOMPI_PER_KAS).to_integral_value())
            except InvalidOperation:
                refund_sompi = None
        actual_output: Decimal | None = None
        raw_amount_to = data.get("amountTo")
        if raw_amount_to not in (None, ""):
            try:
                actual_output = Decimal(str(raw_amount_to))
            except InvalidOperation:
                actual_output = None
        return PartnerStatusResult(
            partner_status=raw_status,
            mapped_status=mapped,
            payin_hash=optional_hash(data.get("payinHash")),
            payout_hash=optional_hash(data.get("payoutHash")),
            refund_hash=refund_hash,
            refund_amount_sompi=refund_sompi if refund_sompi and refund_sompi > 0 else None,
            actual_output_decimal=actual_output,
        )

    async def request_refund(self, *, provider_order_id: str, refund_address: str) -> None:
        await self._request("POST", "/exchange/refund", body={"id": provider_order_id, "address": refund_address})


def _same_address(rail: StablecoinRail, a: str, b: str) -> bool:
    if rail in (StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT, StablecoinRail.BNB_USDT):
        return a.strip().lower() == b.strip().lower()
    return a.strip() == b.strip()


def _payment_to_response(payment: ExternalInvoicePayment, *, now: datetime) -> InvoiceSwapPaymentResponse:
    rail = StablecoinRail(payment.rail)
    chain, asset, decimals, _ = RAIL_META[rail]
    in_flight = payment.status in {"confirming", "exchanging", "sending"}
    elapsed = (now - payment.created_at).total_seconds() if payment.created_at else 0.0
    delayed = in_flight and elapsed >= DELAYED_THRESHOLD_SECONDS
    return InvoiceSwapPaymentResponse(
        payment_id=payment.id,
        quote_id=payment.quote_id,
        network=payment.network,
        source=payment.source,
        rail=payment.rail,
        chain=chain,
        asset=asset,
        recipient_address=payment.recipient_address,
        output_amount=payment.amount_decimal,
        output_amount_atomic=str(int(payment.amount_atomic)),
        output_decimals=decimals,
        refund_address=payment.refund_address,
        deposit_address=payment.deposit_address,
        deposit_amount_sompi=payment.deposit_amount_sompi,
        deposit_amount_kas=_format_kas(payment.deposit_amount_sompi),
        platform_fee_sompi=0,
        platform_fee_kas="0",
        total_buyer_sompi=payment.total_buyer_sompi,
        total_buyer_kas=_format_kas(payment.total_buyer_sompi),
        oracle_kas_usd=format(payment.oracle_kas_usd.normalize(), "f"),
        spread_bps=payment.spread_bps,
        status=payment.status,
        late_delivery=payment.late_delivery,
        excess_payout=payment.excess_payout,
        delayed=delayed,
        buyer_kas_txid=payment.buyer_kas_txid,
        payout_tx_hash=payment.payout_tx_hash,
        payout_output_index=payment.payout_output_index,
        actual_output_atomic=None if payment.actual_output_atomic is None else str(int(payment.actual_output_atomic)),
        refund_txid=payment.refund_txid,
        refund_amount_sompi=payment.refund_amount_sompi,
        refund_amount_kas=None if payment.refund_amount_sompi is None else _format_kas(payment.refund_amount_sompi),
        quote_expires_at=payment.quote_expires_at,
        send_expires_at=payment.send_expires_at,
        invoice_expires_at=payment.invoice_expires_at,
        unpaid_expires_at=payment.unpaid_expires_at,
        settled_at=payment.settled_at,
        simulated=payment.simulated,
        error_code=payment.error_code,
        error_message=payment.error_message,
        created_at=payment.created_at,
        updated_at=payment.updated_at,
    )


async def _record_event(
    db: AsyncSession,
    payment_id: UUID,
    from_status: str | None,
    to_status: str,
    reason: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    db.add(
        ExternalInvoiceEvent(
            payment_id=payment_id,
            from_status=from_status,
            to_status=to_status,
            reason=reason,
            detail=detail,
        )
    )


async def _record_outreach_lead_if_eligible(
    db: AsyncSession,
    payment: ExternalInvoicePayment,
    *,
    now: datetime,
) -> None:
    """Record only opted-in public store domains after verified Mainnet delivery."""
    if (
        payment.simulated
        or payment.network != "kaspa:mainnet"
        or payment.status != "delivered"
        or not payment.outreach_opt_in
        or payment.outreach_recorded
        or not payment.store_domain
    ):
        return
    domain = payment.store_domain.strip().lower()
    domain_hash = _sha256_hex(domain)
    suppressed = (
        await db.execute(
            select(OutreachSuppression.domain_sha256).where(OutreachSuppression.domain_sha256 == domain_hash)
        )
    ).scalar_one_or_none()
    if suppressed is not None:
        payment.outreach_recorded = True
        return
    # Exclude existing KasGate merchants whose upstream URLs already use this domain.
    existing_urls = (await db.execute(select(Endpoint.upstream_url).where(Endpoint.upstream_url != ""))).scalars().all()
    for url in existing_urls:
        host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
        if host == domain or host.endswith(f".{domain}"):
            payment.outreach_recorded = True
            return
    week = _week_monday(now)
    stmt = (
        pg_insert(MerchantOutreachLead)
        .values(domain=domain, first_seen_week=week, last_seen_week=week, seen_count=1)
        .on_conflict_do_update(
            index_elements=[MerchantOutreachLead.domain],
            set_={
                "last_seen_week": week,
                "seen_count": MerchantOutreachLead.seen_count + 1,
                "updated_at": now,
            },
        )
    )
    await db.execute(stmt)
    payment.outreach_recorded = True


async def create_quote(
    db: AsyncSession,
    redis: Redis | None,
    settings: Settings,
    http_client: httpx.AsyncClient,
    *,
    payload: InvoiceSwapQuoteRequest,
    oracle_quote: OracleQuote,
    client_ip: str,
    country_code: str | None = None,
    now: datetime | None = None,
) -> InvoiceSwapQuoteResponse:
    current = now or datetime.now(UTC)
    if not settings.invoice_swaps_active or settings.invoice_swaps_kill_switch:
        raise InvoiceSwapError("payment_unavailable", "Invoice swaps are currently unavailable.", 503)

    is_simulated = settings.swap_provider_mode == "mock"
    if settings.kaspa_network == "kaspa:mainnet" and (is_simulated or payload.test_scenario is not None):
        raise InvoiceSwapError("unsupported_asset", "Simulated scenarios are not permitted on Mainnet.", 422)
    if payload.test_scenario is not None and payload.test_scenario not in VALID_TEST_SCENARIOS:
        raise InvoiceSwapError("unsupported_asset", "Unknown test scenario.", 422)

    screener = SanctionsScreener(settings)
    screener.check_country(country_code)

    ip_hash = _sha256_hex(client_ip)
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:q:m:{ip_hash}", limit=10, window_seconds=60, fail_closed=False
    )
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:q:h:{ip_hash}", limit=60, window_seconds=3600, fail_closed=False
    )

    try:
        (
            rail,
            chain,
            asset,
            decimals,
            amount_decimal,
            amount_atomic,
            amount_usd,
            recipient_address,
        ) = parse_rail_and_amount(
            chain=payload.chain,
            asset=payload.asset,
            amount_text=payload.amount,
            recipient_address=payload.recipient_address,
            source=payload.source,
            memo=payload.memo,
            destination_tag=payload.destination_tag,
            call_data=payload.call_data,
        )
    except InvoiceSwapError as exc:
        if exc.code == "amount_out_of_range":
            raise _amount_out_of_range(settings, exc.message) from None
        raise

    try:
        refund_address = validate_refund_address(
            payload.refund_address,
            prefix=_kaspa_prefix(settings.kaspa_network),
            treasury_address=settings.kasgate_treasury_address,
        )
    except SwapError as exc:
        raise InvoiceSwapError("invalid_request", exc.message, 422) from None

    screener.screen_addresses([recipient_address, refund_address], now=current)

    if (payload.invoice_expires_at - current).total_seconds() < MIN_INVOICE_TTL_SECONDS:
        raise InvoiceSwapError(
            "invoice_expiring",
            "At least 240 seconds must remain before the invoice expires.",
            422,
        )

    try:
        check_single_checkout(settings, amount_usd)
    except SwapCapExceededError:
        raise _amount_out_of_range(settings) from None

    validator = OracleBoundsValidator(
        min_sources=settings.swap_oracle_min_sources,
        max_dispersion_bps=settings.swap_oracle_max_dispersion_bps,
        max_age_seconds=settings.swap_oracle_max_age_seconds,
        now=lambda: current,
    )
    try:
        validated_oracle = validator.validate(oracle_quote)
    except SwapError:
        raise InvoiceSwapError("price_guard", "Live exchange pricing is temporarily unavailable.", 503) from None

    # Build invoice duplicate fingerprint (explicit reference, or single-use x402 deposit address).
    invoice_fingerprint: str | None = None
    encrypted_ref: bytes | None = None
    if payload.invoice_reference:
        invoice_fingerprint = _keyed_fingerprint(
            settings,
            "ref",
            settings.kaspa_network,
            rail.value,
            recipient_address.lower(),
            payload.invoice_reference.strip(),
        )
        encrypted_ref = encrypt_headers({"ref": payload.invoice_reference.strip()})
    elif payload.source == "x402":
        invoice_fingerprint = _keyed_fingerprint(
            settings,
            "x402",
            settings.kaspa_network,
            rail.value,
            recipient_address.lower(),
        )

    if invoice_fingerprint is not None:
        existing_active = (
            await db.execute(
                select(ExternalInvoicePayment.id).where(
                    ExternalInvoicePayment.network == settings.kaspa_network,
                    ExternalInvoicePayment.invoice_fingerprint == invoice_fingerprint,
                    ExternalInvoicePayment.status.not_in(("expired", "cancelled", "refunded")),
                )
            )
        ).scalar_one_or_none()
        if existing_active is not None:
            raise InvoiceSwapError(
                "duplicate_invoice", "An active or completed payment already exists for this invoice.", 409
            )

    # Warn if the same recipient + amount was recently paid without an invoice reference.
    duplicate_warning = False
    if invoice_fingerprint is None:
        recent_same = (
            await db.execute(
                select(ExternalInvoicePayment.id).where(
                    ExternalInvoicePayment.network == settings.kaspa_network,
                    ExternalInvoicePayment.rail == rail.value,
                    func.lower(ExternalInvoicePayment.recipient_address) == recipient_address.lower(),
                    ExternalInvoicePayment.amount_atomic == Decimal(amount_atomic),
                    ExternalInvoicePayment.created_at >= current - timedelta(hours=24),
                    ExternalInvoicePayment.status.not_in(("expired", "cancelled", "refunded")),
                )
            )
        ).scalar_one_or_none()
        duplicate_warning = recent_same is not None

    if is_simulated:
        raw_kas = (amount_usd / validated_oracle.kas_usd_rate) * (
            Decimal(10_000 + settings.swap_mock_spread_bps) / Decimal(10_000)
        )
        deposit_sompi = kas_to_sompi_ceil(raw_kas)
        deposit_kas = sompi_to_kas(deposit_sompi)
        if deposit_kas < MOCK_MIN_KAS:
            raise _amount_out_of_range(
                settings, "Quoted KAS amount is below the minimum.", min_deposit_kas=MOCK_MIN_KAS
            )
        partner_quote = PartnerQuoteResult(
            provider="mock",
            rate_id=f"sim-{_sha256_hex(f'{current.isoformat()}:{recipient_address}:{amount_atomic}')[:24]}",
            deposit_amount_sompi=deposit_sompi,
            valid_until=current + timedelta(seconds=MOCK_QUOTE_TTL_SECONDS),
            min_amount_kas=MOCK_MIN_KAS,
            max_amount_kas=Decimal("1000000"),
        )
    else:
        client = StrictInvoicePartnerClient(settings, http_client)
        partner_quote = await client.get_quote(rail=rail, output_amount=Decimal(amount_decimal))
        deposit_kas = sompi_to_kas(partner_quote.deposit_amount_sompi)
        if deposit_kas < partner_quote.min_amount_kas or deposit_kas > partner_quote.max_amount_kas:
            raise _amount_out_of_range(
                settings,
                "Amount is outside the supported swap range.",
                min_deposit_kas=partner_quote.min_amount_kas,
                max_deposit_kas=partner_quote.max_amount_kas,
            )

    computed_spread, _ = spread_bps(
        validated_oracle.kas_usd_rate,
        amount_usd,
        partner_quote.deposit_amount_sompi,
    )
    if computed_spread > settings.swap_max_spread_bps:
        raise InvoiceSwapError("price_guard", "Quoted exchange spread exceeds the safety threshold.", 422)

    quote_expires_at = min(partner_quote.valid_until, current + timedelta(seconds=MAX_QUOTE_TTL_SECONDS))
    send_expires_at = quote_expires_at - timedelta(seconds=SEND_CLOSE_BUFFER_SECONDS)
    if send_expires_at <= current:
        raise InvoiceSwapError("quote_expired", "Swap quote validity window is too short.", 503)

    row = ExternalInvoiceQuote(
        network=settings.kaspa_network,
        source=payload.source,
        rail=rail.value,
        chain=chain,
        asset=asset,
        recipient_address=recipient_address,
        amount_decimal=amount_decimal,
        amount_atomic=Decimal(amount_atomic),
        amount_usd=amount_usd,
        refund_address=refund_address,
        invoice_expires_at=payload.invoice_expires_at,
        invoice_reference_encrypted=encrypted_ref,
        invoice_fingerprint=invoice_fingerprint,
        provider=partner_quote.provider,
        provider_rate_id=partner_quote.rate_id,
        deposit_amount_sompi=partner_quote.deposit_amount_sompi,
        platform_fee_sompi=0,
        total_buyer_sompi=partner_quote.deposit_amount_sompi,
        oracle_kas_usd=validated_oracle.kas_usd_rate,
        oracle_sources_used=validated_oracle.sources_used,
        oracle_dispersion_bps=validated_oracle.dispersion_bps,
        spread_bps=computed_spread,
        quote_expires_at=quote_expires_at,
        send_expires_at=send_expires_at,
        simulated=is_simulated,
        test_scenario=payload.test_scenario,
        consumed=False,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    kas_str = _format_kas(row.deposit_amount_sompi)
    return InvoiceSwapQuoteResponse(
        quote_id=row.id,
        network=row.network,
        source=row.source,
        rail=row.rail,
        chain=chain,
        asset=asset,
        recipient_address=row.recipient_address,
        output_amount=row.amount_decimal,
        output_amount_atomic=str(amount_atomic),
        output_decimals=decimals,
        refund_address=row.refund_address,
        deposit_amount_sompi=row.deposit_amount_sompi,
        deposit_amount_kas=kas_str,
        platform_fee_sompi=0,
        platform_fee_kas="0",
        total_buyer_sompi=row.total_buyer_sompi,
        total_buyer_kas=kas_str,
        oracle_kas_usd=format(row.oracle_kas_usd.normalize(), "f"),
        spread_bps=row.spread_bps,
        quote_expires_at=row.quote_expires_at,
        send_expires_at=row.send_expires_at,
        invoice_expires_at=row.invoice_expires_at,
        simulated=row.simulated,
        duplicate_warning=duplicate_warning,
    )


async def create_payment(
    db: AsyncSession,
    redis: Redis | None,
    settings: Settings,
    http_client: httpx.AsyncClient,
    *,
    payload: InvoiceSwapPaymentCreateRequest,
    idempotency_key: str | None,
    payment_secret: str | None,
    client_ip: str,
    country_code: str | None = None,
    now: datetime | None = None,
) -> InvoiceSwapPaymentResponse:
    current = now or datetime.now(UTC)
    if not settings.invoice_swaps_active or settings.invoice_swaps_kill_switch:
        raise InvoiceSwapError("payment_unavailable", "Invoice swaps are currently unavailable.", 503)

    if not idempotency_key or not idempotency_key.strip() or len(idempotency_key.strip()) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise InvoiceSwapError("invalid_request", "Idempotency-Key header is required.", 400)
    if (
        not payment_secret
        or len(payment_secret.strip()) < MIN_SECRET_LENGTH
        or len(payment_secret.strip()) > MAX_SECRET_LENGTH
    ):
        raise InvoiceSwapError("invalid_request", "X-Payment-Secret header must be at least 32 characters.", 400)

    idem_hash = _sha256_hex(idempotency_key.strip())
    secret_hash = _sha256_hex(payment_secret.strip())
    normalized_domain = normalize_public_store_domain(payload.store_domain)
    if payload.outreach_opt_in and normalized_domain is None:
        raise InvoiceSwapError("invalid_request", "A public store domain is required when opting in to outreach.", 422)

    body_hash = _sha256_hex(
        json.dumps(
            {
                "quote_id": str(payload.quote_id),
                "max_total_kas": format(payload.max_total_kas.normalize(), "f"),
                "confirmed": payload.confirmed,
                "store_domain": normalized_domain,
                "outreach_opt_in": payload.outreach_opt_in,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )

    existing = (
        await db.execute(select(ExternalInvoicePayment).where(ExternalInvoicePayment.idempotency_key_hash == idem_hash))
    ).scalar_one_or_none()
    if existing is not None:
        if not hmac.compare_digest(existing.secret_hash, secret_hash):
            raise InvoiceSwapError("conflict", "Idempotency key is already used.", 409)
        if existing.request_body_hash != body_hash:
            raise InvoiceSwapError("conflict", "Idempotency key was already used with a different request.", 409)
        return _payment_to_response(existing, now=current)

    screener = SanctionsScreener(settings)
    screener.check_country(country_code)

    ip_hash = _sha256_hex(client_ip)
    # Fail closed on new orders if Redis is unavailable.
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:o:m:{ip_hash}", limit=3, window_seconds=60, fail_closed=True
    )
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:o:d:{ip_hash}", limit=10, window_seconds=86400, fail_closed=True
    )

    open_unpaid_count = int(
        (
            await db.execute(
                select(func.count(ExternalInvoicePayment.id)).where(
                    ExternalInvoicePayment.client_ip_hash == ip_hash,
                    ExternalInvoicePayment.status.in_(("creating", "awaiting_payment")),
                    ExternalInvoicePayment.buyer_kas_txid.is_(None),
                    ExternalInvoicePayment.unpaid_expires_at > current,
                )
            )
        ).scalar_one()
    )
    if open_unpaid_count >= 3:
        raise InvoiceSwapError("rate_limited", "Too many unpaid open orders. Complete or cancel one first.", 429)

    quote = (
        await db.execute(
            select(ExternalInvoiceQuote).where(ExternalInvoiceQuote.id == payload.quote_id).with_for_update()
        )
    ).scalar_one_or_none()
    if quote is None:
        raise InvoiceSwapError("quote_expired", "Quote not found or expired.", 404)
    if quote.consumed:
        raise InvoiceSwapError("quote_expired", "Quote has already been used.", 409)
    if current >= quote.send_expires_at or current >= quote.quote_expires_at:
        raise InvoiceSwapError("quote_expired", "Quote has expired. Request a new quote.", 422)
    if (quote.invoice_expires_at - current).total_seconds() < MIN_INVOICE_TTL_SECONDS:
        raise InvoiceSwapError(
            "invoice_expiring",
            "At least 240 seconds must remain before the invoice expires.",
            422,
        )

    screener.screen_addresses([quote.recipient_address, quote.refund_address], now=current)

    refund_hash = _sha256_hex(quote.refund_address.lower())
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:o:r:{refund_hash}", limit=5, window_seconds=86400, fail_closed=True
    )

    max_sompi = int((payload.max_total_kas * SOMPI_PER_KAS).to_integral_value())
    if quote.total_buyer_sompi > max_sompi:
        raise InvoiceSwapError("price_guard", "Quoted KAS total exceeds max_total_kas.", 422)

    if quote.invoice_fingerprint is not None:
        dup = (
            await db.execute(
                select(ExternalInvoicePayment.id).where(
                    ExternalInvoicePayment.network == quote.network,
                    ExternalInvoicePayment.invoice_fingerprint == quote.invoice_fingerprint,
                    ExternalInvoicePayment.status.not_in(("expired", "cancelled", "refunded")),
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise InvoiceSwapError(
                "duplicate_invoice", "An active or completed payment already exists for this invoice.", 409
            )

    # Enforce shared $250 / $2,500 / $10,000 caps under the shared SWAP_CAP_LOCK_KEY.
    try:
        await enforce_invoice_swap_caps(
            db,
            settings,
            recipient_address=quote.recipient_address,
            amount_usd=quote.amount_usd,
            now=current,
        )
    except SwapCapExceededError as exc:
        if Decimal(quote.amount_usd) > settings.swap_beta_max_checkout_usd:
            raise _amount_out_of_range(settings) from None
        raise _amount_out_of_range(settings, exc.message, daily=True) from None

    rail = StablecoinRail(quote.rail)
    if quote.simulated:
        if settings.kaspa_network == "kaspa:mainnet":
            raise InvoiceSwapError("payment_unavailable", "Simulated orders are not allowed on Mainnet.", 422)
        order_id = f"sim-ord-{_sha256_hex(f'{quote.id}:{idem_hash}')[:24]}"
        deposit_addr = _simulated_deposit_address(order_id, quote.network)
        partner_order = PartnerOrderResult(
            provider="mock",
            provider_order_id=order_id,
            deposit_address=deposit_addr,
            deposit_amount_sompi=quote.deposit_amount_sompi,
            expected_output_decimal=Decimal(quote.amount_decimal),
            payout_address=quote.recipient_address,
            refund_address=quote.refund_address,
            valid_until=quote.quote_expires_at,
            partner_status="waiting",
        )
    else:
        client = StrictInvoicePartnerClient(settings, http_client)
        partner_order = await client.create_order(
            rail=rail,
            output_amount=Decimal(quote.amount_decimal),
            payout_address=quote.recipient_address,
            refund_address=quote.refund_address,
            rate_id=quote.provider_rate_id,
        )

    # Strict rate and address binding: withhold deposit instructions if anything changed.
    terms_match = (
        partner_order.deposit_amount_sompi == quote.deposit_amount_sompi
        and partner_order.expected_output_decimal == Decimal(quote.amount_decimal)
        and _same_address(rail, partner_order.payout_address, quote.recipient_address)
        and partner_order.refund_address.strip().lower() == quote.refund_address.strip().lower()
        and partner_order.deposit_address.strip().lower() != quote.refund_address.strip().lower()
        and partner_order.deposit_address.strip().lower() != settings.kasgate_treasury_address.strip().lower()
    )
    if not terms_match:
        logger.warning("invoice swap partner order terms mismatched accepted quote %s", quote.id)
        raise InvoiceSwapError(
            "price_guard",
            "Swap partner changed the quoted terms. Deposit instructions were withheld.",
            409,
        )

    # Order creation can only shorten quote expiry.
    effective_quote_expiry = min(quote.quote_expires_at, partner_order.valid_until)
    effective_send_expiry = effective_quote_expiry - timedelta(seconds=SEND_CLOSE_BUFFER_SECONDS)
    unpaid_expires_at = effective_quote_expiry + timedelta(seconds=UNPAID_GRACE_SECONDS)
    if effective_send_expiry <= current:
        raise InvoiceSwapError("quote_expired", "Swap order expiry window is too short.", 422)

    quote.consumed = True
    payment = ExternalInvoicePayment(
        quote_id=quote.id,
        network=quote.network,
        source=quote.source,
        rail=quote.rail,
        chain=quote.chain,
        asset=quote.asset,
        recipient_address=quote.recipient_address,
        amount_decimal=quote.amount_decimal,
        amount_atomic=quote.amount_atomic,
        amount_usd=quote.amount_usd,
        refund_address=quote.refund_address,
        invoice_reference_encrypted=quote.invoice_reference_encrypted,
        invoice_fingerprint=quote.invoice_fingerprint,
        store_domain=normalized_domain,
        outreach_opt_in=payload.outreach_opt_in,
        provider=partner_order.provider,
        provider_order_id=partner_order.provider_order_id,
        deposit_address=partner_order.deposit_address,
        deposit_amount_sompi=partner_order.deposit_amount_sompi,
        platform_fee_sompi=0,
        total_buyer_sompi=partner_order.deposit_amount_sompi,
        oracle_kas_usd=quote.oracle_kas_usd,
        spread_bps=quote.spread_bps,
        quote_expires_at=effective_quote_expiry,
        send_expires_at=effective_send_expiry,
        invoice_expires_at=quote.invoice_expires_at,
        unpaid_expires_at=unpaid_expires_at,
        status="awaiting_payment",
        partner_status=partner_order.partner_status,
        secret_hash=secret_hash,
        idempotency_key_hash=idem_hash,
        request_body_hash=body_hash,
        client_ip_hash=ip_hash,
        simulated=quote.simulated,
        test_scenario=quote.test_scenario,
    )
    db.add(payment)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise InvoiceSwapError(
            "duplicate_invoice", "An active or completed payment already exists for this invoice.", 409
        ) from None
    await _record_event(db, payment.id, "creating", "awaiting_payment", reason="order_created")
    await db.commit()
    await db.refresh(payment)
    return _payment_to_response(payment, now=current)


async def _load_authorized_payment(
    db: AsyncSession,
    *,
    payment_id: UUID,
    payment_secret: str | None,
    for_update: bool = False,
) -> ExternalInvoicePayment:
    if not payment_secret or not payment_secret.strip():
        raise InvoiceSwapError("not_found", "Payment not found.", 404)
    stmt = select(ExternalInvoicePayment).where(ExternalInvoicePayment.id == payment_id)
    if for_update:
        stmt = stmt.with_for_update()
    payment = (await db.execute(stmt)).scalar_one_or_none()
    if payment is None:
        raise InvoiceSwapError("not_found", "Payment not found.", 404)
    provided_hash = _sha256_hex(payment_secret.strip())
    if not hmac.compare_digest(payment.secret_hash, provided_hash):
        raise InvoiceSwapError("not_found", "Payment not found.", 404)
    return payment


async def get_payment(
    db: AsyncSession,
    redis: Redis | None,
    *,
    payment_id: UUID,
    payment_secret: str | None,
    client_ip: str,
    now: datetime | None = None,
) -> InvoiceSwapPaymentResponse:
    current = now or datetime.now(UTC)
    ip_hash = _sha256_hex(client_ip)
    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:r:m:{ip_hash}", limit=60, window_seconds=60, fail_closed=False
    )
    payment = await _load_authorized_payment(db, payment_id=payment_id, payment_secret=payment_secret)
    return _payment_to_response(payment, now=current)


async def submit_payment_tx(
    db: AsyncSession,
    settings: Settings,
    *,
    payment_id: UUID,
    payment_secret: str | None,
    txid: str,
    buyer_verifier: NodeBuyerTxVerifier | None = None,
    now: datetime | None = None,
) -> InvoiceSwapPaymentResponse:
    current = now or datetime.now(UTC)
    tx_norm = txid.strip().lower()
    if not _HEX64_RE.fullmatch(tx_norm):
        raise InvoiceSwapError("invalid_request", "Transaction id must be 64 hexadecimal characters.", 422)

    payment = await _load_authorized_payment(db, payment_id=payment_id, payment_secret=payment_secret, for_update=True)
    if payment.buyer_kas_txid == tx_norm:
        return _payment_to_response(payment, now=current)
    if payment.buyer_kas_txid is not None and payment.buyer_kas_txid != tx_norm:
        raise InvoiceSwapError("conflict", "A different Kaspa transaction is already bound to this payment.", 409)
    if payment.status in {"cancelled", "expired", "delivered", "refunded"}:
        raise InvoiceSwapError("conflict", f"Payment cannot accept a transaction in status {payment.status}.", 409)
    if payment.deposit_address is None:
        raise InvoiceSwapError("payment_unavailable", "Payment has no deposit address.", 409)

    if not payment.simulated and buyer_verifier is not None:
        try:
            await buyer_verifier.verify(
                tx_id=tx_norm,
                deposit_address=payment.deposit_address,
                swap_input_sompi=payment.deposit_amount_sompi,
                treasury_address=settings.kasgate_treasury_address,
                protocol_fee_sompi=0,
                deposit_confirmed_by_provider=False,
                provider_payin_txid=None,
            )
        except Exception as exc:
            raise InvoiceSwapError("invalid_request", f"Kaspa deposit could not be verified: {exc}", 422) from None

    prev = payment.status
    payment.buyer_kas_txid = tx_norm
    payment.status = "confirming"
    payment.monitor_until = current + timedelta(days=MONITOR_WINDOW_DAYS)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise InvoiceSwapError("conflict", "This Kaspa transaction is already bound to another payment.", 409) from None
    await _record_event(db, payment.id, prev, "confirming", reason="buyer_tx_submitted")
    await db.commit()
    await db.refresh(payment)
    return _payment_to_response(payment, now=current)


def _apply_simulated_scenario(payment: ExternalInvoicePayment, *, now: datetime) -> None:
    """Advance a Testnet simulated payment deterministically based on test_scenario."""
    scenario = payment.test_scenario or "success"
    if payment.buyer_kas_txid is None:
        if scenario == "expired" or now >= payment.unpaid_expires_at:
            payment.status = "expired"
            payment.partner_status = "expired"
            payment.resolved_at = now
        return

    tx_seed = f"{payment.id}:{payment.buyer_kas_txid}:{scenario}"
    payout_hash = _sha256_hex(f"payout:{tx_seed}")
    refund_hash = _sha256_hex(f"refund:{tx_seed}")

    if scenario == "success":
        payment.status = "delivered"
        payment.partner_status = "finished"
        payment.payout_tx_hash = payout_hash
        payment.payout_output_index = 0
        payment.actual_output_atomic = payment.amount_atomic
        payment.settled_at = now
        payment.resolved_at = now
        payment.late_delivery = now > payment.invoice_expires_at
    elif scenario == "late_delivery":
        payment.status = "delivered"
        payment.partner_status = "finished"
        payment.payout_tx_hash = payout_hash
        payment.payout_output_index = 0
        payment.actual_output_atomic = payment.amount_atomic
        payment.settled_at = now
        payment.resolved_at = now
        payment.late_delivery = True
    elif scenario == "underpaid":
        payment.status = "refund_pending"
        payment.partner_status = "failed"
        payment.error_code = "underpaid_deposit"
        payment.error_message = "Deposit was below the required amount. Refund requested."
    elif scenario == "overpaid":
        payment.status = "needs_review"
        payment.partner_status = "hold"
        payment.excess_payout = True
        payment.error_code = "overpaid_deposit"
        payment.error_message = "Deposit exceeded the quoted amount. Manual review required."
    elif scenario == "refunded":
        payment.status = "refunded"
        payment.partner_status = "refunded"
        payment.refund_txid = refund_hash
        payment.refund_amount_sompi = max(payment.deposit_amount_sompi - 100_000, 1)
        payment.resolved_at = now
    elif scenario == "stuck":
        payment.status = "exchanging"
        payment.partner_status = "exchanging"
    elif scenario == "compliance":
        payment.status = "needs_review"
        payment.partner_status = "hold"
        payment.error_code = "compliance_review"
        payment.error_message = "Payment is under swap partner review."
    elif scenario == "expired":
        payment.status = "refund_pending"
        payment.partner_status = "expired"
        payment.error_code = "quote_expired"
        payment.error_message = "Deposit arrived after the quote window expired. Monitoring for refund."


async def sync_payment(
    db: AsyncSession,
    redis: Redis | None,
    settings: Settings,
    http_client: httpx.AsyncClient,
    *,
    payment_id: UUID,
    payment_secret: str | None,
    destination_verifier: RailDestinationVerifier | None = None,
    now: datetime | None = None,
) -> InvoiceSwapPaymentResponse:
    current = now or datetime.now(UTC)
    payment = await _load_authorized_payment(db, payment_id=payment_id, payment_secret=payment_secret, for_update=True)

    await enforce_redis_counter(
        redis, key=f"kasgate:invswap:sync:{payment.id}", limit=1, window_seconds=15, fail_closed=False
    )

    if payment.status in {"delivered", "refunded", "cancelled"}:
        return _payment_to_response(payment, now=current)

    prev = payment.status
    if payment.simulated:
        _apply_simulated_scenario(payment, now=current)
        if payment.status != prev:
            await _record_event(db, payment.id, prev, payment.status, reason="simulated_sync")
        await db.commit()
        await db.refresh(payment)
        return _payment_to_response(payment, now=current)

    if not payment.provider_order_id:
        return _payment_to_response(payment, now=current)

    client = StrictInvoicePartnerClient(settings, http_client)
    partner = await client.get_status(provider_order_id=payment.provider_order_id)
    payment.partner_status = partner.partner_status
    if partner.payin_hash and payment.buyer_kas_txid is None and _HEX64_RE.fullmatch(partner.payin_hash):
        payment.buyer_kas_txid = partner.payin_hash.lower()
        payment.monitor_until = current + timedelta(days=MONITOR_WINDOW_DAYS)

    if partner.partner_status in _PARTNER_HOLD_STATUSES:
        payment.status = "needs_review"
        payment.error_code = "compliance_review"
        payment.error_message = "Payment is under swap partner review."
    elif partner.partner_status == "finished" and partner.payout_hash:
        rail = StablecoinRail(payment.rail)
        if destination_verifier is None:
            payment.status = "sending"
        else:
            check = await destination_verifier.check(
                rail=rail,
                provider=payment.provider,
                tx_hash=partner.payout_hash,
                recipient=payment.recipient_address,
                amount_usd=payment.amount_usd,
            )
            if check.verified and check.proof is not None:
                expected_atomic = int(payment.amount_atomic)
                proven_atomic = int(check.proof.amount_atomic)
                payment.payout_tx_hash = check.proof.tx_hash
                payment.payout_output_index = 0
                payment.actual_output_atomic = Decimal(proven_atomic)
                if proven_atomic == expected_atomic:
                    payment.status = "delivered"
                    payment.settled_at = current
                    payment.resolved_at = current
                    payment.late_delivery = current > payment.invoice_expires_at
                    await _record_outreach_lead_if_eligible(db, payment, now=current)
                elif proven_atomic > expected_atomic:
                    payment.excess_payout = True
                    payment.status = "delivered"
                    payment.settled_at = current
                    payment.resolved_at = current
                    payment.late_delivery = current > payment.invoice_expires_at
                    await _record_outreach_lead_if_eligible(db, payment, now=current)
                else:
                    payment.status = "needs_review"
                    payment.error_code = "payout_mismatch"
                    payment.error_message = "Delivered amount did not match the invoice amount."
            elif check.outcome is DestinationOutcome.REJECTED:
                payment.status = "needs_review"
                payment.error_code = "payout_mismatch"
                payment.error_message = "Destination transfer verification did not match the invoice."
            else:
                payment.status = "sending"
    elif partner.partner_status == "refunded" and partner.refund_hash:
        payment.refund_txid = partner.refund_hash
        payment.refund_amount_sompi = partner.refund_amount_sompi
        payment.status = "refunded"
        payment.resolved_at = current
    elif partner.mapped_status == "expired":
        if payment.buyer_kas_txid is not None:
            # A funded order never expires as unpaid; monitor for refund or delivery.
            payment.status = "refund_pending"
        elif current >= payment.unpaid_expires_at:
            payment.status = "expired"
            payment.resolved_at = current
    else:
        payment.status = partner.mapped_status

    if payment.status != prev:
        await _record_event(
            db,
            payment.id,
            prev,
            payment.status,
            reason="partner_sync",
            detail={"partner_status": partner.partner_status},
        )
    await db.commit()
    await db.refresh(payment)
    return _payment_to_response(payment, now=current)


async def cancel_payment(
    db: AsyncSession,
    *,
    payment_id: UUID,
    payment_secret: str | None,
    now: datetime | None = None,
) -> InvoiceSwapPaymentResponse:
    current = now or datetime.now(UTC)
    payment = await _load_authorized_payment(db, payment_id=payment_id, payment_secret=payment_secret, for_update=True)
    if payment.status == "cancelled":
        return _payment_to_response(payment, now=current)
    if payment.status != "awaiting_payment" or payment.buyer_kas_txid is not None:
        raise InvoiceSwapError("conflict", "Only unpaid orders awaiting payment can be cancelled.", 409)
    prev = payment.status
    payment.status = "cancelled"
    payment.resolved_at = current
    await _record_event(db, payment.id, prev, "cancelled", reason="buyer_cancelled")
    await db.commit()
    await db.refresh(payment)
    return _payment_to_response(payment, now=current)
