import base64
import binascii
import hashlib
import ipaddress
import re
import secrets
import uuid
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    SerializerFunctionWrapHandler,
    StrictInt,
    ValidationError,
    computed_field,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from app.agent_listings import (
    AGENT_DEFAULT_PRICE_SOMPI,
    AgentDetails,
    AgentRead,
    AgentUpdate,
    ListingType,
    Visibility,
)
from app.config import (
    BPS_DENOMINATOR,
    PLATFORM_FEE_BPS,
    SOMPI_PER_KAS,
    KaspaNetwork,
    get_settings,
)
from app.fees import (
    FEE_MIN_SOMPI,
    FEE_VERSION_V1,
    FEE_VERSION_V2,
    KASRELAY_FEE_BPS,
    MIN_VAULT_CLOSE_SOMPI,
    X402_FEE_BPS_MAX,
    X402_FEE_BPS_V1,
    X402_FEE_BPS_V2,
    current_fee_version,
    x402_fee_bps,
)
from app.kaspa_types import KASPA_ADDRESS_RE as KASPA_ADDRESS_RE
from app.kaspa_types import MAX_SOMPI as MAX_SOMPI
from app.kaspa_types import SOMPI_STR_RE as SOMPI_STR_RE
from app.kaspa_types import TX_ID_RE as TX_ID_RE
from app.kaspa_types import Sompi, SompiStr, validate_kaspa_address, validate_tx_id
from app.models import (
    PREPAID_EXPIRY_DAYS_MAX,
    TRIAL_DAILY_CAP_DEFAULT,
    TRIAL_DAILY_CAP_MAX,
    TRIAL_MAX_CALLS,
    WEBHOOK_EVENT_TYPES,
    PriceCurrency,
    SettlementStatus,
)
from app.reputation import (
    MIN_CALLS_FOR_DISTINCT_PAYER,
    MIN_COUNTED_CALLS_FOR_SCORE,
    MIN_DISTINCT_PAYERS_FOR_SCORE,
)
from app.x402_v2 import (
    EXACT_V2_MAX_ACCEPTS,
    ExactV2Requirements,
    PaymentExtensions,
    PaymentIdentifierExtension,
    ResourceInfo,
    decode_header_json,
    encode_canonical_header,
)
from app.x25519 import is_low_order_x25519

HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED"
HEADER_PAYMENT_SIGNATURE = "PAYMENT-SIGNATURE"
HEADER_X_PAYMENT = "X-PAYMENT"
HEADER_PAYMENT_RESPONSE = "PAYMENT-RESPONSE"
HEADER_K402_PAYMENT = "X-K402-Payment"
# CONTRACT v2.11 prepaid credit: the signed debit on a paid call and the debit receipt on its response.
HEADER_PREPAID_DEBIT = "X-KasGate-Prepaid"
HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt"
# Scoped agent budget key (kgb_...): server-side per-call, daily, and total spend caps.
HEADER_AGENT_BUDGET_KEY = "X-KasGate-Agent-Key"
# Buyer-signed GET /v1/prepaid/balance and GET /v1/prepaid/refunds/status: unix seconds + Schnorr signature
# over build_prepaid_balance_read_message / build_prepaid_refunds_read_message (same headers, distinct Purpose).
HEADER_BALANCE_TIMESTAMP = "X-KasGate-Balance-Timestamp"
HEADER_BALANCE_SIGNATURE = "X-KasGate-Balance-Signature"
# CONTRACT v2.12 free trial calls: the offer on a 402, the signed trial call, and the trial state on its response.
HEADER_TRIAL_OFFER = "X-KasGate-Trial-Offer"
HEADER_TRIAL_CALL = "X-KasGate-Trial"
HEADER_TRIAL_RECEIPT = "X-KasGate-Trial-Receipt"
HEADER_TRIAL_LIMIT = "X-KasGate-Trial-Limit"
HEADER_TRIAL_REMAINING = "X-KasGate-Trial-Remaining"
# Failed-delivery auto-credit: on the failing response when the call was credited back to prepaid there and then.
HEADER_FAILED_DELIVERY_CREDIT = "X-KasGate-Credit"
# kasgate-channels-v1 (testnet-10): the buyer-signed cumulative voucher on a channel-paid call.
HEADER_CHANNEL_VOUCHER = "X-KasGate-Channel-Voucher"
CHANNEL_SCHEME = "kasgate-channel-v1"
HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash"
HEADER_RECEIPT = "X-KasGate-Receipt"
# CONTRACT v2.14: failed-delivery credits returned by signed POST /v1/prepaid/credits/status.
CREDIT_STATUS_ACTION = "credits"
DEFAULT_CREDIT_STATUS_LIMIT = 10
MAX_CREDIT_STATUS_LIMIT = 100

PROXY_PATH_PREFIX = "/p"
MAX_HEADER_BYTES = 40_960
MAX_RAW_TX_CHARS = 24_000
PAYMENT_PAYLOAD_PREFIX = "kasgate:v1:"
NONCE_RE = r"^[0-9a-f]{32}$"
AUTH_PURPOSE = "Sign in to the KasGate merchant dashboard. This does not authorise any payment."
REGISTER_PURPOSE = "Register this address as a KasGate merchant. This does not authorise any payment."
PAYOUT_LINK_PURPOSE = (
    "Link this Kaspa address as your KasGate merchant payout address. This does not authorise any payment."
)
STEP_UP_PURPOSE = (
    "Confirm your identity to update your KasGate merchant payout settings. This does not authorise any payment."
)

K402_VERSION = "0.2"
K402_PAYMENT_ID_RE = r"^p_[0-9a-f]{16}$"
MAX_K402_HEADER_CHARS = 256
# Uniqueness tag added to the merchant output of every k402 offer: 0 .. K402_TAG_SPACE - 1 sompi (< 0.01 KAS).
# k402 transactions carry no payload nonce or payerProof, so the exact amounts are the only thing that ties a txid to
# one offer; the tag makes a bystander's own offer for the same endpoint very unlikely to match someone else's tx.
K402_TAG_SPACE = 1_000_000
K402_NETWORK_BY_CONFIG: dict[str, str] = {"kaspa:testnet-10": "testnet-10", "kaspa:mainnet": "mainnet"}
PaymentScheme = Literal["kaspa-exact-v1", "k402-kaspa-utxo", "kaspa-exact-v2"]
K402Network = Literal["testnet-10", "mainnet"]
SLUG_RE = r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$"

PREPAID_SCHEME = "kasgate-prepaid-v1"
PREPAID_DEBIT_PURPOSE = "kasgate:v1:prepaid-debit"
PREPAID_BALANCE_READ_PURPOSE = "kasgate:v1:prepaid-balance-read"
PREPAID_REFUNDS_READ_PURPOSE = "kasgate:v1:refunds-status-read"
PREPAID_BALANCE_READ_TOLERANCE_SECONDS = 300
# Body-Hash of a request without a body.
PREPAID_EMPTY_BODY_HASH = "-"
PREPAID_BODY_HASH_RE = r"^(?:[0-9a-f]{64}|-)$"
PREPAID_PATH_MAX_LENGTH = 2048
MAX_PREPAID_HEADER_CHARS = 512

TRIAL_SCHEME = "kasgate-trial-v1"
TRIAL_CALL_PURPOSE = "kasgate:v1:trial-call"

# CONTRACT v2.13 prepaid refunds.
PREPAID_REFUND_PURPOSE = "kasgate:v1:prepaid-refund"
PREPAID_REFUND_PAYLOAD_PREFIX = "kasgate:v1:refund:"
PREPAID_REFUND_REASON_MAX_LENGTH = 300
PrepaidRefundAction = Literal["request", "cancel", "status"]
PrepaidRefundStatus = Literal["requested", "paying", "payout_submitted", "paid", "rejected", "cancelled"]
PrepaidRefundPayoutStatus = Literal["pending", "confirmed", "invalid", "duplicate", "abandoned"]

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
USD_MICROS_PER_DOLLAR = 1_000_000
MAX_USD_MICROS = 1_000_000_000_000_000  # $1e9
UsdMicros = Annotated[int, Field(gt=0, le=MAX_USD_MICROS)]
UsdDecimal = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=8)]
FreeTrialCalls = Annotated[int, Field(strict=True, ge=0, le=TRIAL_MAX_CALLS)]
TrialDailyCap = Annotated[int, Field(strict=True, ge=1, le=TRIAL_DAILY_CAP_MAX)]
PrepaidExpiryDays = Annotated[int, Field(strict=True, ge=1, le=PREPAID_EXPIRY_DAYS_MAX)]


def sompi_to_kas(sompi: int) -> str:
    return format(Decimal(sompi) / Decimal(SOMPI_PER_KAS), "f")


class FeeSplit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    total_sompi: int
    merchant_sompi: int
    fee_sompi: int


def compute_fee_split(
    total_sompi: int, min_output_sompi: int | None = None, fee_bps: int = PLATFORM_FEE_BPS
) -> FeeSplit:
    """Output 1 (treasury) fee = max(ceil(total * fee_bps / 10_000), MIN_OUTPUT_SOMPI); Output 0 = total - fee.

    `fee_bps` is the 402 fee rate (app.fees): 100 for fee version 2, which every issued challenge passes explicitly,
    or 150 for KasRelay and retired v1 challenges. The default stays 150 for compatibility with the buyer SDK helper.

    The fee never drops below the KIP-9 output floor, so the treasury output is always relayable.
    Raises ValueError when the merchant output would fall below the floor.
    """
    floor = get_settings().min_output_sompi if min_output_sompi is None else min_output_sompi
    if total_sompi <= 0:
        raise ValueError("total_sompi must be positive")
    if not 0 < fee_bps <= X402_FEE_BPS_MAX:
        raise ValueError(f"fee_bps must be in 1..{X402_FEE_BPS_MAX}")
    pct_fee = (total_sompi * fee_bps + BPS_DENOMINATOR - 1) // BPS_DENOMINATOR
    fee = max(pct_fee, floor)
    merchant = total_sompi - fee
    if merchant < 2 * floor:
        raise ValueError(
            f"price {total_sompi} sompi leaves the merchant output below 2*MIN_OUTPUT_SOMPI={2 * floor} "
            "(needed so a payment with change stays under the KIP-9 storage-mass limit); "
            f"minimum price is {min_price_sompi(floor)} sompi"
        )
    return FeeSplit(total_sompi=total_sompi, merchant_sompi=merchant, fee_sompi=fee)


def min_price_sompi(min_output_sompi: int | None = None) -> int:
    """Cheapest valid total: fee = floor (flat) and merchant = 2*floor.

    Two outputs at the floor already use the whole 100_000 standard storage mass, so any change output
    would make the tx non-standard. A 2*floor merchant output leaves room for change >= ~0.3 KAS.
    """
    floor = get_settings().min_output_sompi if min_output_sompi is None else min_output_sompi
    return 3 * floor


def check_on_chain_price(price_sompi: int) -> None:
    """Raise ValueError unless `price_sompi` is payable on-chain (fee split valid, >= min_price_sompi())."""
    compute_fee_split(price_sompi)


MIN_CHANNEL_PRICE_SOMPI: Final = 41_000_000
"""Channel red-team ruling 3: smallest channel_price_sompi (0.41 KAS, the fee-schedule minimum vault close, i.e.
`app.channel_gateway.min_closable_settled_sompi()`), so the first voucher on any channel can already be closed."""


def _channel_price_floor(value: int) -> int:
    if value < MIN_CHANNEL_PRICE_SOMPI:
        raise ValueError(
            f"channel_price_sompi must be at least {MIN_CHANNEL_PRICE_SOMPI} sompi (0.41 KAS, the minimum vault close "
            "settled amount), so the first voucher on a channel can be closed"
        )
    return value


ChannelPriceSompi = Annotated[StrictInt, Field(le=MAX_SOMPI), AfterValidator(_channel_price_floor)]
"""channel_price_sompi on endpoint create and update: a strict JSON integer (no string, float or bool) >= 0.41 KAS."""


def check_channel_price_sompi(
    *,
    channel_price_sompi: int | None,
    price_sompi: int | None,
    price_currency: PriceCurrency,
    pricing_mode: str,
    prepaid_only: bool,
) -> None:
    """Raise ValueError unless an optional channel increment is allowed on this endpoint."""
    if channel_price_sompi is None:
        return
    if price_currency is not PriceCurrency.KAS or pricing_mode != "flat" or prepaid_only:
        raise ValueError("channel_price_sompi is only valid on a KAS-priced, flat, non-prepaid_only endpoint")
    if price_sompi is None or channel_price_sompi > price_sompi:
        raise ValueError(f"channel_price_sompi must be between {MIN_CHANNEL_PRICE_SOMPI} and price_sompi inclusive")


def usd_micros_to_prepaid_sompi(price_usd_micros: int, kas_usd_rate: Decimal) -> int:
    """Prepaid debit for a USD price: ceil(usd / rate * SOMPI_PER_KAS), at least 1 sompi, WITHOUT the on-chain floor.

    Prepaid debits never touch the chain, so the 0.6 KAS minimum does not apply to them (CONTRACT v2.11).
    """
    if price_usd_micros <= 0:
        raise ValueError("price_usd_micros must be positive")
    if isinstance(kas_usd_rate, bool) or not isinstance(kas_usd_rate, Decimal):
        raise ValueError("kas_usd_rate must be a positive finite Decimal")
    if not kas_usd_rate.is_finite() or kas_usd_rate <= 0:
        raise ValueError("kas_usd_rate must be a positive finite Decimal")
    sompi = (
        Decimal(price_usd_micros) * Decimal(SOMPI_PER_KAS) / (Decimal(USD_MICROS_PER_DOLLAR) * kas_usd_rate)
    ).to_integral_value(rounding=ROUND_CEILING)
    result = max(int(sompi), 1)
    if result > MAX_SOMPI:
        raise ValueError(f"converted price {result} sompi exceeds MAX_SOMPI")
    return result


def usd_micros_to_usd(price_usd_micros: int) -> str:
    """USD amount as a decimal string with micro-dollar precision."""
    return format(Decimal(price_usd_micros) / Decimal(USD_MICROS_PER_DOLLAR), "f")


def usd_micros_to_sompi(price_usd_micros: int, kas_usd_rate: Decimal, min_sompi: int | None = None) -> int:
    """Convert a USD micro-dollar price to sompi: ceil(usd / rate * SOMPI_PER_KAS), then the min-price floor.

    Uses Decimal throughout. The result always passes `compute_fee_split` (raises ValueError if it cannot).
    """
    if price_usd_micros <= 0:
        raise ValueError("price_usd_micros must be positive")
    if isinstance(kas_usd_rate, bool) or not isinstance(kas_usd_rate, Decimal):
        raise ValueError("kas_usd_rate must be a positive finite Decimal")
    if not kas_usd_rate.is_finite() or kas_usd_rate <= 0:
        raise ValueError("kas_usd_rate must be a positive finite Decimal")
    sompi = (
        Decimal(price_usd_micros) * Decimal(SOMPI_PER_KAS) / (Decimal(USD_MICROS_PER_DOLLAR) * kas_usd_rate)
    ).to_integral_value(rounding=ROUND_CEILING)
    if sompi > MAX_SOMPI:
        raise ValueError(f"converted price {sompi} sompi exceeds MAX_SOMPI")
    result = max(int(sompi), min_price_sompi() if min_sompi is None else min_sompi)
    if result > MAX_SOMPI:
        raise ValueError(f"converted price {result} sompi exceeds MAX_SOMPI")
    compute_fee_split(result)
    return result


_BLOCKED_UPSTREAM_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".svc",
    ".svc.cluster.local",
    ".localdomain",
)


def _reject_private_host(url: HttpUrl) -> HttpUrl:
    host = (url.host or "").strip("[]").rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(_BLOCKED_UPSTREAM_SUFFIXES):
        raise ValueError("upstream_url may not target a local host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("upstream_url must use a fully qualified domain name") from None
        return url
    if not ip.is_global or ip.is_multicast:
        raise ValueError("upstream_url may not target a private or reserved IP")
    return url


def normalise_signature(v: object) -> object:
    """Accept 128-hex Schnorr, or Base64 of 64 bytes / 65 bytes (leading header byte dropped)."""
    if not isinstance(v, str):
        return v
    v = v.strip()
    if re.fullmatch(r"[0-9a-fA-F]{128}", v):
        return v.lower()
    try:
        raw = base64.b64decode(v, validate=True)
    except (binascii.Error, ValueError):
        return v
    if len(raw) == 65:
        raw = raw[1:]
    return raw.hex() if len(raw) == 64 else v


def payer_proof_message(nonce: str, tx_id: str) -> str:
    """Message the payer signs with the payerAddress key; binds the PAYMENT-SIGNATURE to its submitter."""
    return f"{PAYMENT_PAYLOAD_PREFIX}{nonce}:{tx_id}"


def new_payment_nonce() -> str:
    return secrets.token_hex(16)


def payment_payload(nonce: str) -> bytes:
    """Exact bytes the payer must put in the transaction payload to bind the tx to one 402 challenge."""
    return f"{PAYMENT_PAYLOAD_PREFIX}{nonce}".encode("ascii")


def build_auth_challenge(purpose: str, domain: str, address: str, nonce: str, expires_at: datetime) -> str:
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {purpose}\n"
        f"Address: {address}\n"
        f"Nonce: {nonce}\n"
        f"Expires: {expires_at.isoformat()}"
    )


def prepaid_body_hash(body: bytes) -> str:
    """Body-Hash of a prepaid debit: SHA-256 hex of the raw request body, or "-" when there is no body."""
    return hashlib.sha256(body).hexdigest() if body else PREPAID_EMPTY_BODY_HASH


def build_prepaid_balance_read_message(*, domain: str, address: str, slug: str, timestamp: int) -> str:
    """The text a buyer signs (depositing P2PK key) to read its own ledger totals
    (deposited, debited, refunded, expired, hold). Its Purpose differs
    from every other KasGate message, so the signature authorises nothing but this read."""
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {PREPAID_BALANCE_READ_PURPOSE}\n"
        f"Address: {address}\n"
        f"Slug: {slug}\n"
        f"Timestamp: {timestamp}"
    )


def build_prepaid_refunds_read_message(*, domain: str, address: str, slug: str, timestamp: int) -> str:
    """The text a buyer signs to read GET /v1/prepaid/refunds/status. Same shape as the balance-read message;
    a distinct Purpose so the signature cannot be reused for a balance read (or anything else)."""
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {PREPAID_REFUNDS_READ_PURPOSE}\n"
        f"Address: {address}\n"
        f"Slug: {slug}\n"
        f"Timestamp: {timestamp}"
    )


def build_prepaid_debit_message(
    *,
    domain: str,
    address: str,
    merchant_id: uuid.UUID,
    method: str,
    path: str,
    body_hash: str,
    amount_sompi: int,
    nonce: str,
    expires_at: datetime,
) -> str:
    """The exact text a buyer signs (kaspa sign_message, depositing P2PK key) to authorise ONE prepaid debit.

    Multi-line like the login challenge, but its Purpose names the prepaid debit, so it can never be confused with a
    `payerProof` or a login/registration challenge. The gateway rebuilds it from the stored challenge and the request
    it is actually serving, never from client-supplied copies.
    """
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {PREPAID_DEBIT_PURPOSE}\n"
        f"Address: {address}\n"
        f"Merchant: {merchant_id}\n"
        f"Method: {method}\n"
        f"Path: {path}\n"
        f"Body-Hash: {body_hash}\n"
        f"Amount: {amount_sompi}\n"
        f"Nonce: {nonce}\n"
        f"Expires: {expires_at.isoformat()}"
    )


def build_prepaid_refund_message(
    *,
    domain: str,
    action: str,
    address: str,
    merchant_id: uuid.UUID,
    amount_sompi: int,
    refund_id: uuid.UUID | None,
    nonce: str,
    expires_at: datetime,
) -> str:
    """The exact text a buyer signs (kaspa sign_message, the depositing P2PK key) to open or cancel ONE refund, to
    read their own refunds with the merchant's reasons (`status`, Amount 0, Refund `-`), or to read their
    failed-delivery credit (`credits`, also Amount 0, Refund `-`).

    Its Purpose differs from a prepaid debit, a trial call, a payerProof and a login, so no other signature can stand
    in for it. A refund signature moves no coins: it only asks the merchant to pay `amount_sompi` back on-chain to
    `address` (the depositing address), and the gateway debits the ledger only once that payout is seen on-chain.
    """
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {PREPAID_REFUND_PURPOSE}\n"
        f"Action: {action}\n"
        f"Address: {address}\n"
        f"Merchant: {merchant_id}\n"
        f"Amount: {amount_sompi}\n"
        f"Refund: {refund_id if refund_id is not None else '-'}\n"
        f"Nonce: {nonce}\n"
        f"Expires: {expires_at.isoformat()}"
    )


def refund_payout_payload(refund_id: uuid.UUID) -> bytes:
    """Payload every refund payout transaction must carry (`kasgate:v1:refund:<refund id hex>`), in both modes.

    KasWare: `sendKaspa(payout_address, amount_sompi, {payload: "kasgate:v1:refund:<hex>"})` (the wallet hex-encodes
    the UTF-8 string, which gives exactly these bytes)."""
    return f"{PREPAID_REFUND_PAYLOAD_PREFIX}{refund_id.hex}".encode("ascii")


def build_trial_call_message(
    *,
    domain: str,
    address: str,
    merchant_id: uuid.UUID,
    slug: str,
    method: str,
    path: str,
    body_hash: str,
    nonce: str,
    expires_at: datetime,
) -> str:
    """The exact text a buyer signs (kaspa sign_message, the P2PK key of `address`) to use ONE free trial call.

    Its Purpose differs from a prepaid debit, a payerProof and a login, so no other signature can stand in for it.
    The gateway rebuilds it from the stored challenge and the request it is actually serving.
    """
    return (
        "KasGate\n"
        f"Domain: {domain}\n"
        f"Purpose: {TRIAL_CALL_PURPOSE}\n"
        f"Address: {address}\n"
        f"Merchant: {merchant_id}\n"
        f"Endpoint: {slug}\n"
        f"Method: {method}\n"
        f"Path: {path}\n"
        f"Body-Hash: {body_hash}\n"
        f"Nonce: {nonce}\n"
        f"Expires: {expires_at.isoformat()}"
    )


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------- x402 headers


class X402Header(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_header(self) -> str:
        return base64.b64encode(self.model_dump_json(exclude_none=True).encode("utf-8")).decode("ascii")

    @classmethod
    def from_header(cls, value: str) -> Self:
        if not value or len(value) > MAX_HEADER_BYTES:
            raise ValueError("header missing or too large")
        try:
            raw = base64.b64decode(value.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("header is not valid Base64") from exc
        return cls.model_validate_json(raw)


class PlatformFee(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    feeTo: str
    feeAmount: SompiStr

    @field_validator("feeTo")
    @classmethod
    def _fee_to(cls, v: str) -> str:
        return validate_kaspa_address(v)


class PaymentRequiredExtra(StrictModel):
    """Scheme-specific metadata locked into the challenge.

    `kasUsdRate` / `quotedAt`: USD-priced quotes only (both or neither). `feeVersion` / `feeBps`: fee version 2
    challenges only (both or neither; app.fees). A legacy v1 challenge on a KAS-priced endpoint has no `extra`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kasUsdRate: Annotated[str, Field(pattern=r"^[0-9]+(?:\.[0-9]+)?$")] | None = None
    quotedAt: datetime | None = None
    feeVersion: Literal[2] | None = None
    feeBps: Annotated[int, Field(ge=0, le=X402_FEE_BPS_MAX)] | None = None

    @field_validator("kasUsdRate")
    @classmethod
    def _rate(cls, v: str | None) -> str | None:
        if v is None:
            return None
        rate = Decimal(v)
        if not rate.is_finite() or rate <= 0:
            raise ValueError("kasUsdRate must be a positive finite decimal string")
        return format(rate, "f")

    @model_validator(mode="after")
    def _pairs(self) -> Self:
        if (self.kasUsdRate is None) != (self.quotedAt is None):
            raise ValueError("kasUsdRate and quotedAt go together")
        if (self.feeVersion is None) != (self.feeBps is None):
            raise ValueError("feeVersion and feeBps go together")
        if self.kasUsdRate is None and self.feeVersion is None:
            raise ValueError("extra must carry a USD quote or a fee version")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Absent pairs are omitted on the wire, so a v1 USD quote keeps its exact legacy shape.
        data: dict[str, Any] = handler(self)
        return {key: value for key, value in data.items() if value is not None}


class PaymentRequired(X402Header):
    """Body of the PAYMENT-REQUIRED header. `amount` is the TOTAL the payer sends across both outputs."""

    x402Version: Literal[2] = 2
    scheme: Literal["kaspa-exact-v1"] = "kaspa-exact-v1"
    network: KaspaNetwork
    asset: Literal["KAS"] = "KAS"
    amount: SompiStr
    payTo: str
    platformFee: PlatformFee
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    expiresAt: datetime
    maxTimeoutSeconds: Annotated[int, Field(gt=0)] | None = Field(default=None, exclude_if=lambda value: value is None)
    extra: PaymentRequiredExtra | None = None

    @field_validator("payTo")
    @classmethod
    def _pay_to(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @model_validator(mode="after")
    def _check_split(self) -> Self:
        for addr in (self.payTo, self.platformFee.feeTo):
            validate_kaspa_address(addr, self.network)
        if self.network == "kaspa:mainnet" and self.fee_version != FEE_VERSION_V2:
            raise ValueError("mainnet challenges are fee version 2 only (no 150 bps fallback)")
        split = compute_fee_split(int(self.amount), fee_bps=self.fee_bps)
        if int(self.platformFee.feeAmount) != split.fee_sompi:
            raise ValueError(f"platformFee.feeAmount must be {split.fee_sompi} for amount {self.amount}")
        return self

    @classmethod
    def from_header(cls, value: str) -> Self:
        """Decode a PAYMENT-REQUIRED header into the kaspa-exact-v1 terms.

        CONTRACT v2.10 headers are a `PaymentRequiredEnvelope`; its `kaspa-exact-v1` accepts entry is returned. A flat
        pre-v2.10 header is still accepted as is.
        """
        data = decode_header_json(value, MAX_HEADER_BYTES)
        if isinstance(data, dict) and "accepts" in data:
            return cls.model_validate(PaymentRequiredEnvelope.model_validate(data).v1_terms().model_dump())
        return cls.model_validate(data)

    @property
    def fee_version(self) -> int:
        """2 when the challenge carries `extra.feeVersion`, else the legacy 1."""
        return FEE_VERSION_V2 if self.extra is not None and self.extra.feeVersion == FEE_VERSION_V2 else FEE_VERSION_V1

    @property
    def fee_bps(self) -> int:
        """The rate this challenge was priced at: `extra.feeBps` (fee version 2) or the retired legacy 150."""
        if self.extra is not None and self.extra.feeVersion == FEE_VERSION_V2 and self.extra.feeBps is not None:
            return self.extra.feeBps
        return X402_FEE_BPS_V1

    @property
    def merchant_amount_sompi(self) -> int:
        return int(self.amount) - int(self.platformFee.feeAmount)

    @property
    def fee_amount_sompi(self) -> int:
        return int(self.platformFee.feeAmount)

    @classmethod
    def for_endpoint(
        cls,
        price_sompi: int,
        pay_to: str,
        nonce: str,
        expires_at: datetime,
        extra: PaymentRequiredExtra | None = None,
        *,
        fee_bps: int | None = None,
    ) -> Self:
        """Terms at the current request's fee version (app.fees): v2 adds `extra.feeVersion` / `extra.feeBps`."""
        settings = get_settings()
        version = current_fee_version()
        resolved_fee_bps = x402_fee_bps(version) if fee_bps is None else fee_bps
        fee_bps = resolved_fee_bps
        if version == FEE_VERSION_V2:
            update = {"feeVersion": FEE_VERSION_V2, "feeBps": fee_bps}
            extra = (
                PaymentRequiredExtra.model_validate(update)
                if extra is None
                else PaymentRequiredExtra.model_validate({**extra.model_dump(exclude_none=True), **update})
            )
        split = compute_fee_split(price_sompi, fee_bps=fee_bps)
        return cls(
            nonce=nonce,
            expiresAt=expires_at,
            network=settings.kaspa_network,
            amount=str(split.total_sompi),
            payTo=pay_to,
            platformFee=PlatformFee(feeTo=settings.kasgate_treasury_address, feeAmount=str(split.fee_sompi)),
            extra=extra,
        )


class QuoteResponse(PaymentRequired):
    """GET /v1/quote/{slug}: on-chain kaspa-exact terms plus the effective channel increment when eligible."""

    channel_price_sompi: int | None = None


class KasGateV1Requirements(StrictModel):
    """The `kaspa-exact-v1` entry of the CONTRACT v2.10 `accepts[]`: the v1 terms without `x402Version`.

    Official kaspa-x402 clients skip this entry (unknown scheme); KasGate clients select it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    scheme: Literal["kaspa-exact-v1"]
    network: KaspaNetwork
    asset: Literal["KAS"]
    amount: SompiStr
    payTo: str
    platformFee: PlatformFee
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    expiresAt: datetime
    maxTimeoutSeconds: Annotated[int, Field(gt=0)] | None = Field(default=None, exclude_if=lambda value: value is None)
    extra: PaymentRequiredExtra | None = None

    @model_validator(mode="after")
    def _same_rules_as_v1(self) -> Self:
        self.as_payment_required()
        return self

    def as_payment_required(self) -> PaymentRequired:
        return PaymentRequired.model_validate({"x402Version": 2, **self.model_dump()})

    @classmethod
    def from_required(cls, required: PaymentRequired) -> Self:
        data = required.model_dump(exclude={"x402Version"})
        data["maxTimeoutSeconds"] = required.maxTimeoutSeconds or get_settings().payment_max_age_seconds
        return cls.model_validate(data)


AcceptsEntry = Annotated[ExactV2Requirements | KasGateV1Requirements, Field(discriminator="scheme")]


class Private402Metadata(StrictModel):
    """kasgate-private-402-v1: the published seller key; `kid` = first 16 hex of SHA-256(raw 32 pubkey bytes)."""

    v: Literal[1] = 1
    pubkey: str
    kid: str


class KasRelayChallengeMetadata(BaseModel):
    """KasRelay 402 challenge metadata: unit price, settlement route, nonce, TTL and auditable fee breakdown."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal[1] = 1
    unit_price_sompi: int = Field(ge=1)
    settlement_route: Literal["direct-l1", "vault"]
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    ttl_seconds: int = Field(ge=1)
    operator_share_sompi: int = Field(ge=0)
    platform_fee_sompi: int = Field(ge=0)
    fee_bps: int = Field(ge=0, le=X402_FEE_BPS_MAX)
    network_fee_policy: Literal["pass_through_at_cost"] = "pass_through_at_cost"


class KasGateEnvelopeExtension(BaseModel):
    """extensions.kasgate of a PAYMENT-REQUIRED envelope (Private 402 and/or KasRelay metadata)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    private402: Private402Metadata | None = None
    kasrelay: KasRelayChallengeMetadata | None = None

    @model_validator(mode="after")
    def _non_empty(self) -> Self:
        if self.private402 is None and self.kasrelay is None:
            raise ValueError("kasgate extension must carry private402 or kasrelay metadata")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        return {key: value for key, value in data.items() if value is not None}


class EnvelopeExtensions(BaseModel):
    """x402 v2 extensions of PAYMENT-REQUIRED: the payment-identifier extension (exactly when the exact entry is
    offered) and, for a Private 402 endpoint, kasgate.private402."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, strict=True)

    payment_identifier: PaymentIdentifierExtension | None = Field(default=None, alias="payment-identifier")
    kasgate: KasGateEnvelopeExtension | None = None
    bazaar: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)


class PaymentRequiredEnvelope(BaseModel):
    """Body of the CONTRACT v2.10 PAYMENT-REQUIRED header: an x402 v2 envelope offering both bindings.

    * `accepts[0]` is the community kaspa-x402 `exact` / `kaspa-exact-v2` standard-native offer (merchant gets the full
      list price, no platform fee), present whenever the price is payable on that path.
    * The `kaspa-exact-v1` entry carries KasGate's own nonce-bound terms with the atomic merchant/treasury split.
    * Backward compatibility: the same v1 terms are ALSO mirrored at the top level (`scheme`, `network`, `asset`,
      `amount`, `payTo`, `platformFee`, `nonce`, `expiresAt`), so pre-v2.10 readers that look up those keys keep
      working. The envelope schema allows additional top-level properties, so official clients ignore the mirror.
    * Encoded as canonical (key-sorted) JSON then standard Base64, like @kaspa-x402/core.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    x402Version: Literal[2]
    resource: ResourceInfo
    accepts: Annotated[list[AcceptsEntry], Field(min_length=1, max_length=EXACT_V2_MAX_ACCEPTS)]
    extensions: EnvelopeExtensions | None = None
    error: Annotated[str, Field(max_length=500)] | None = None
    # v1 mirror (pre-v2.10 flat header fields)
    scheme: Literal["kaspa-exact-v1"]
    network: KaspaNetwork
    asset: Literal["KAS"]
    amount: SompiStr
    payTo: str
    platformFee: PlatformFee
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    expiresAt: datetime
    maxTimeoutSeconds: Annotated[int, Field(gt=0)] | None = Field(default=None, exclude_if=lambda value: value is None)
    extra: PaymentRequiredExtra | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        v1 = [entry for entry in self.accepts if isinstance(entry, KasGateV1Requirements)]
        v2 = [entry for entry in self.accepts if isinstance(entry, ExactV2Requirements)]
        if len(v1) != 1 or len(v2) > 1:
            raise ValueError("accepts must hold exactly one kaspa-exact-v1 entry and at most one exact entry")
        if v1[0].model_dump() != self.model_dump(include=set(KasGateV1Requirements.model_fields)):
            raise ValueError("top-level kaspa-exact-v1 terms must mirror the kaspa-exact-v1 accepts entry")
        if v2 and not isinstance(self.accepts[0], ExactV2Requirements):
            raise ValueError("the exact (kaspa-exact-v2) entry must come first")
        if bool(v2) != (self.extensions is not None and self.extensions.payment_identifier is not None):
            raise ValueError("the payment-identifier extension is advertised exactly when the exact entry is")
        extensions = self.extensions
        if (
            extensions is not None
            and extensions.payment_identifier is None
            and extensions.kasgate is None
            and extensions.bazaar is None
        ):
            raise ValueError("extensions must carry at least one extension")
        if v2 and (v2[0].network != v1[0].network or v2[0].payTo != v1[0].payTo):
            raise ValueError("both bindings must pay the same merchant on the same network")
        return self

    @classmethod
    def build(
        cls,
        required: PaymentRequired,
        exact: ExactV2Requirements | None,
        *,
        resource_url: str,
        description: str | None = None,
        error: str | None = None,
        private402: Private402Metadata | None = None,
        kasrelay: KasRelayChallengeMetadata | None = None,
        bazaar: dict[str, Any] | None = None,
    ) -> Self:
        required = required.model_copy(
            update={"maxTimeoutSeconds": required.maxTimeoutSeconds or get_settings().payment_max_age_seconds}
        )
        accepts: list[ExactV2Requirements | KasGateV1Requirements] = []
        if exact is not None:
            accepts.append(exact)
        accepts.append(KasGateV1Requirements.from_required(required))
        return cls(
            x402Version=2,
            resource=ResourceInfo(url=resource_url, description=description),
            accepts=accepts,
            extensions=_envelope_extensions(exact is not None, private402, kasrelay, bazaar),
            error=error,
            **required.model_dump(exclude={"x402Version"}),
        )

    def private402(self) -> Private402Metadata | None:
        """extensions.kasgate.private402 when the envelope carries one."""
        if self.extensions is None or self.extensions.kasgate is None:
            return None
        return self.extensions.kasgate.private402

    def kasrelay(self) -> KasRelayChallengeMetadata | None:
        """extensions.kasgate.kasrelay when the envelope carries one."""
        if self.extensions is None or self.extensions.kasgate is None:
            return None
        return self.extensions.kasgate.kasrelay

    def v1_terms(self) -> PaymentRequired:
        return next(e for e in self.accepts if isinstance(e, KasGateV1Requirements)).as_payment_required()

    def exact_v2(self) -> ExactV2Requirements | None:
        return next((e for e in self.accepts if isinstance(e, ExactV2Requirements)), None)

    def wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    def to_header(self) -> str:
        return encode_canonical_header(self.wire())

    @classmethod
    def from_header(cls, value: str) -> Self:
        return cls.model_validate(decode_header_json(value, MAX_HEADER_BYTES))


def _envelope_extensions(
    with_identifier: bool,
    private402: Private402Metadata | None,
    kasrelay: KasRelayChallengeMetadata | None = None,
    bazaar: dict[str, Any] | None = None,
) -> EnvelopeExtensions | None:
    if not with_identifier and private402 is None and kasrelay is None and bazaar is None:
        return None
    identifier = PaymentExtensions.required_identifier().payment_identifier if with_identifier else None
    kasgate = (
        KasGateEnvelopeExtension(private402=private402, kasrelay=kasrelay)
        if private402 is not None or kasrelay is not None
        else None
    )
    return EnvelopeExtensions(payment_identifier=identifier, kasgate=kasgate, bazaar=bazaar)


class PaymentSignature(X402Header):
    """Body of the PAYMENT-SIGNATURE header. `rawTx` is the JSON-serialised signed Kaspa transaction."""

    txId: str
    rawTx: str = Field(min_length=2, max_length=MAX_RAW_TX_CHARS)
    payerAddress: str
    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    payerProof: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
    """Schnorr sign_message(payer_proof_message(nonce, txId)) by payerAddress's key; stops mempool front-running."""

    @field_validator("payerProof", mode="before")
    @classmethod
    def _proof(cls, v: object) -> object:
        return normalise_signature(v)

    @field_validator("txId")
    @classmethod
    def _tx(cls, v: str) -> str:
        return validate_tx_id(v)

    @field_validator("payerAddress")
    @classmethod
    def _payer(cls, v: str) -> str:
        return validate_kaspa_address(v)


class PaymentResponse(X402Header):
    txId: str
    settled: Literal[True] = True
    network: KaspaNetwork
    usdValueAtSettlement: UsdDecimal

    @field_validator("txId")
    @classmethod
    def _tx(cls, v: str) -> str:
        return validate_tx_id(v)


# ---------------------------------------------------------------- k402 (kaspa-402/k402 PROTOCOL.md, scheme kaspa-utxo)


def k402_network_label(network: str) -> str:
    """k402 wire network name for a KasGate network (``kaspa:testnet-10`` -> ``testnet-10``), never the CAIP form."""
    try:
        return K402_NETWORK_BY_CONFIG[network]
    except KeyError as exc:
        raise ValueError(f"unsupported Kaspa network: {network}") from exc


def new_k402_payment_id() -> str:
    return "p_" + secrets.token_hex(8)


def new_k402_tag() -> int:
    return secrets.randbelow(K402_TAG_SPACE)


class K402FacilitatorFee(StrictModel):
    """``facilitator_fee`` of a k402 offer: the KasGate treasury output, paid as output 1 by ``HotWallet.pay``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sompi: SompiStr
    to: str
    by: Literal["kasgate"] = "kasgate"

    @field_validator("to")
    @classmethod
    def _to(cls, v: str) -> str:
        return validate_kaspa_address(v)


class K402UtxoOffer(StrictModel):
    """One ``kaspa-utxo`` entry of a k402 402 body.

    ``amount_sompi`` is the merchant output only; ``facilitator_fee.sompi`` is the exact KasGate fee for the offer total
    ``amount_sompi + facilitator_fee.sompi``: 1% of the total, rounded up to a whole sompi, with a minimum of
    0.2 KAS (KasRelay endpoints: 1.5%). The total is at least
    ``3 * MIN_OUTPUT_SOMPI`` (0.6 KAS).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme: Literal["kaspa-utxo"] = "kaspa-utxo"
    network: K402Network
    amount_sompi: SompiStr
    pay_to: str
    payment_id: Annotated[str, Field(pattern=K402_PAYMENT_ID_RE)]
    expires: Annotated[int, Field(gt=0)]
    description: Annotated[str, Field(max_length=200)] = ""
    facilitator_fee: K402FacilitatorFee

    @model_validator(mode="after")
    def _check_split(self) -> Self:
        settings = get_settings()
        expected_network = k402_network_label(settings.kaspa_network)
        if self.network != expected_network:
            raise ValueError(f"k402 network must be '{expected_network}' on this gateway")
        for address in (self.pay_to, self.facilitator_fee.to):
            validate_kaspa_address(address, settings.kaspa_network)
        # The k402 offer carries no endpoint role, so parsing accepts both supported rates on every network.
        # Settlement checks the exact rate of the endpoint: 100 bps for standard endpoints, 150 bps for KasRelay.
        rates: tuple[int, ...] = (X402_FEE_BPS_V2, KASRELAY_FEE_BPS)
        fees = [compute_fee_split(self.total_sompi, fee_bps=bps).fee_sompi for bps in rates]
        if int(self.facilitator_fee.sompi) not in fees:
            raise ValueError(f"facilitator_fee.sompi must be {fees[0]} for a {self.total_sompi} sompi total")
        if self.total_sompi < min_price_sompi():
            raise ValueError(f"offer total must be at least {min_price_sompi()} sompi")
        return self

    @field_validator("pay_to")
    @classmethod
    def _pay_to(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @property
    def merchant_sompi(self) -> int:
        return int(self.amount_sompi)

    @property
    def fee_sompi(self) -> int:
        return int(self.facilitator_fee.sompi)

    @property
    def total_sompi(self) -> int:
        return int(self.amount_sompi) + int(self.facilitator_fee.sompi)

    @classmethod
    def for_endpoint(
        cls,
        price_sompi: int,
        pay_to: str,
        payment_id: str,
        expires_at: datetime,
        *,
        tag_sompi: int,
        description: str = "",
        fee_bps: int | None = None,
    ) -> Self:
        """Offer for ``price_sompi + tag_sompi`` split like a challenge of that total at the current fee version."""
        if not 0 <= tag_sompi < K402_TAG_SPACE:
            raise ValueError("tag_sompi is outside the k402 tag space")
        settings = get_settings()
        resolved_fee_bps = x402_fee_bps() if fee_bps is None else fee_bps
        split = compute_fee_split(price_sompi + tag_sompi, fee_bps=resolved_fee_bps)
        return cls(
            network=k402_network_label(settings.kaspa_network),
            amount_sompi=str(split.merchant_sompi),
            pay_to=pay_to,
            payment_id=payment_id,
            expires=int(expires_at.timestamp()),
            description=description[:200],
            facilitator_fee=K402FacilitatorFee(to=settings.kasgate_treasury_address, sompi=str(split.fee_sompi)),
        )


class K402PaymentHeader(BaseModel):
    """``X-K402-Payment: kaspa-utxo <txid> <payment_id>``. Only the ``kaspa-utxo`` scheme is accepted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme: Literal["kaspa-utxo"]
    tx_id: str
    payment_id: Annotated[str, Field(pattern=K402_PAYMENT_ID_RE)]

    @field_validator("tx_id")
    @classmethod
    def _tx(cls, v: str) -> str:
        return validate_tx_id(v)

    @classmethod
    def from_header(cls, value: str) -> Self:
        """Raises ValueError (pydantic ``ValidationError`` included) for anything but exactly three valid tokens."""
        if not value or len(value) > MAX_K402_HEADER_CHARS:
            raise ValueError(f"{HEADER_K402_PAYMENT} header missing or too large")
        parts = value.strip().split()
        if len(parts) != 3:
            raise ValueError(f"{HEADER_K402_PAYMENT} must be '<scheme> <txid> <payment_id>'")
        return cls.model_validate({"scheme": parts[0], "tx_id": parts[1], "payment_id": parts[2]})

    def to_header(self) -> str:
        return f"{self.scheme} {self.tx_id} {self.payment_id}"


class PrepaidOffer(StrictModel):
    """CONTRACT v2.11: how to pay this endpoint from a prepaid balance (deposit once on-chain, then signed debits).

    `amount` is the per-call debit in sompi (USD-priced endpoints: the current quote, without the 0.6 KAS on-chain
    floor). The deposit itself is an ordinary kaspa-exact-v1 split payment of at least `minDepositSompi`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme: Literal["kasgate-prepaid-v1"] = "kasgate-prepaid-v1"
    network: KaspaNetwork
    asset: Literal["KAS"] = "KAS"
    amount: SompiStr
    payTo: str
    merchantId: uuid.UUID
    prepaidOnly: bool
    minDepositSompi: SompiStr
    depositQuoteUrl: str
    depositUrl: str
    challengeUrl: str
    # Unsigned GET of this URL returns spendable_sompi (and expires_at); agents should not expect balance_sompi.
    balanceUrl: str
    fundAndPayUrl: str | None = None


# CONTRACT v2.10: a fresh-challenge 402 body lists the kaspa-exact-v1 terms, the k402 offer and the kaspa-x402
# `exact` (kaspa-exact-v2) entry; each client family skips the schemes it does not know.
class ChannelOffer(StrictModel):
    """kasgate-channels-v1: pay this endpoint from an open covenant channel (testnet-10 only)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme: Literal["kasgate-channel-v1"] = "kasgate-channel-v1"
    network: Literal["kaspa:testnet-10"] = "kaspa:testnet-10"
    price_sompi: int = Field(gt=0)
    header: Literal["X-KasGate-Channel-Voucher"] = "X-KasGate-Channel-Voucher"
    params_url: str
    open_url: Literal["/v1/channels"] = "/v1/channels"
    one_step_supported: bool = True


PaymentOffer = Annotated[
    PaymentRequired | K402UtxoOffer | ExactV2Requirements | PrepaidOffer | ChannelOffer, Field(discriminator="scheme")
]


class X402ErrorBody(StrictModel):
    """Error body. On a 402 it is also a k402 offer body: ``k402`` is set and ``accepts`` lists every way to pay
    (the KasGate ``kaspa-exact-v1`` terms, identical to the ``PAYMENT-REQUIRED`` header, then the k402 ``kaspa-utxo``
    offer). k402 clients skip the entry whose scheme they do not know."""

    error: Literal[
        "payment_required",
        "invalid_payment_header",
        "payment_replayed",
        "payment_expired",
        "fee_rate_mismatch",
        "payment_not_found",
        "underpaid",
        "invalid_fee_split",
        "wrong_network",
        "tx_rejected",
        "rpc_unavailable",
        "service_unavailable",
        "rate_limited",
        "price_unavailable",
        "endpoint_not_found",
        "method_not_allowed",
        "upstream_error",
        "invalid_exact_payment",
        "insufficient_balance",
        "prepaid_cap_exceeded",
        "trial_exhausted",
        # CONTRACT v2.13 prepaid refunds
        "invalid_payer",
        "invalid_signature",
        "invalid_cursor",
        "invalid_status",
        "challenge_expired",
        "challenge_replayed",
        "refund_too_small",
        "refund_amount_required",
        "refund_already_open",
        "refund_not_found",
        "refund_not_cancellable",
        "refund_not_claimable",
        "refund_not_rejectable",
        "refund_closed",
        "invalid_payout",
        "payout_replayed",
        "payout_abandoned",
        "too_many_attempts",
        # kasgate-private-402-v1 (Phase 4A)
        "private_not_enabled",
        "private_method_unsupported",
        "private_envelope_invalid",
        "private_addresses_exhausted",
        # KasRelay idempotency (Wave 4)
        "invalid_idempotency_key",
        "idempotency_conflict",
        "idempotency_in_progress",
    ]
    message: str
    k402: Literal["0.2"] | None = None
    accepts: list[PaymentOffer] | None = None
    trial: "TrialOffer | None" = None
    """Present on a 402 from an endpoint with free trial calls; mirrors X-KasGate-Trial-Offer."""
    extensions: dict[str, Any] | None = None
    """kasgate-private-402-v1: on a 402 from a Private 402 endpoint, `{"kasgate": {"private402": {v, pubkey, kid}}}`."""

    @model_serializer(mode="wrap")
    def _omit_absent_trial(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """``trial`` and ``extensions`` are additive: leave them out of every error body that carries none."""
        data: dict[str, Any] = handler(self)
        for key in ("trial", "extensions"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


# ---------------------------------------------------------------- merchants


class MerchantCreate(StrictModel):
    """Registration requires a wallet signature over a challenge from POST /v1/auth/challenge?purpose=register."""

    kaspa_address: str
    display_name: str = Field(min_length=1, max_length=120)
    email: EmailStr | None = None
    contact_handle: str | None = Field(default=None, max_length=64)
    challenge: str = Field(min_length=16, max_length=512)
    public_key: str = Field(pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")
    signature: str = Field(pattern=r"^[0-9a-f]{128}$")

    @field_validator("public_key", mode="before")
    @classmethod
    def _lower_pub(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("signature", mode="before")
    @classmethod
    def _sig(cls, v: object) -> object:
        return normalise_signature(v)

    @field_validator("contact_handle", mode="before")
    @classmethod
    def _handle(cls, v: object) -> object:
        if v is None:
            return None
        if not isinstance(v, str):
            return v
        cleaned = v.strip()
        if not cleaned:
            return None
        if not cleaned.startswith("@"):
            cleaned = f"@{cleaned}"
        if not re.fullmatch(r"@[A-Za-z0-9_]{1,32}", cleaned):
            raise ValueError("contact_handle must be an X handle like @builderhandle (1-32 letters, numbers, or _)")
        return cleaned

    @field_validator("kaspa_address")
    @classmethod
    def _addr(cls, v: str) -> str:
        return validate_kaspa_address(v)


class PayoutProfileRead(ReadModel):
    payout_mode: Literal["kas", "stablecoin"] = "kas"
    settlement_asset: Literal["usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"] | None = None
    settlement_address: str | None = None
    updated_at: datetime | None = None


class MerchantRead(ReadModel):
    id: uuid.UUID
    kaspa_address: str | None = None
    display_name: str
    email: str | None
    email_verified_at: datetime | None = None
    contact_handle: str | None = None
    is_active: bool
    created_at: datetime
    prepaid_expiry_days: int | None = None
    """CONTRACT v2.13: default prepaid credit expiry in days after the latest deposit (None = never expires)."""
    refund_basis_default: Literal["usd_value", "kas_amount"] = Field(
        default="kas_amount",
        description=(
            "Default basis of a refund created without amount_kas or amount_usd. usd_value "
            "refunds the remaining original USD value, converted to KAS at the order's locked "
            "rate. kas_amount refunds the remaining original KAS amount, valued in USD at the "
            "order's locked rate. Default: kas_amount."
        ),
    )
    filing_currency: str = Field(
        default="USD",
        description=(
            "Currency the merchant files taxes in: USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, "
            "HKD, SEK, NOK, DKK or RON. Default: USD."
        ),
    )
    has_passkey: bool = False
    payout_configured: bool = False
    payout_profile: PayoutProfileRead | None = None


class MerchantUpdate(StrictModel):
    """PATCH /v1/merchants/me. Only fields present in the body change; `prepaid_expiry_days: null` = never expire."""

    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    prepaid_expiry_days: PrepaidExpiryDays | None = None
    refund_basis_default: Literal["usd_value", "kas_amount"] | None = Field(
        default=None,
        description=(
            "Default basis of a refund created without amount_kas or amount_usd. usd_value "
            "refunds the remaining original USD value, converted to KAS at the order's locked "
            "rate. kas_amount refunds the remaining original KAS amount, valued in USD at the "
            "order's locked rate. Default: kas_amount. Omit this field to keep the current "
            "setting. Any value other than usd_value or kas_amount, including null, returns 422."
        ),
    )
    filing_currency: str | None = Field(
        default=None,
        description=(
            "Currency the merchant files taxes in: USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, "
            "HKD, SEK, NOK, DKK or RON. Omit this field to keep the current setting. Any other value, "
            "including null, returns 422."
        ),
    )

    @field_validator("filing_currency")
    @classmethod
    def _filing_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        allowed = ("USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF", "NZD", "SGD", "HKD", "SEK", "NOK", "DKK", "RON")
        code = value.strip().upper()
        if code not in allowed:
            raise ValueError("filing_currency must be one of " + ", ".join(allowed))
        return code

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field to change")
        if "display_name" in self.model_fields_set and self.display_name is None:
            raise ValueError("display_name cannot be null")
        if "refund_basis_default" in self.model_fields_set and self.refund_basis_default is None:
            raise ValueError("refund_basis_default cannot be null")
        if "filing_currency" in self.model_fields_set and self.filing_currency is None:
            raise ValueError("filing_currency cannot be null")
        return self


class MerchantCreated(BaseModel):
    merchant: MerchantRead
    api_key: str = Field(
        description="Long-lived automation key (kg_...). Shown once. 'Authorization: Bearer <api_key>'."
    )
    session_token: str = Field(
        description="Dashboard session (kgs_...) issued alongside, so the web cookie never holds the api_key."
    )
    expires_at: datetime


class SessionIssued(BaseModel):
    merchant: MerchantRead
    session_token: str = Field(description="Dashboard session (kgs_...), 7-day TTL. Does NOT rotate the api_key.")
    expires_at: datetime


class AuthChallengeRequest(StrictModel):
    kaspa_address: str
    purpose: Literal["login", "register", "payout_link", "step_up"] = "login"

    @field_validator("kaspa_address")
    @classmethod
    def _addr(cls, v: str) -> str:
        return validate_kaspa_address(v)


class AuthChallenge(BaseModel):
    kaspa_address: str
    challenge: str = Field(description="Exact message the wallet must sign with sign_message.")
    expires_at: datetime


class AuthVerifyRequest(StrictModel):
    kaspa_address: str
    challenge: str = Field(min_length=16, max_length=512)
    public_key: str = Field(pattern=r"^(?:[0-9a-f]{64}|0[23][0-9a-f]{64})$")
    signature: str = Field(pattern=r"^[0-9a-f]{128}$")

    @field_validator("kaspa_address")
    @classmethod
    def _addr(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @field_validator("public_key", mode="before")
    @classmethod
    def _lower(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("signature", mode="before")
    @classmethod
    def _normalise_signature(cls, v: object) -> object:
        return normalise_signature(v)


# ---------------------------------------------------------------- endpoints


AgentRole = Literal["research", "finance", "coding", "media", "scraping", "data", "agent-worker", "kaspa-node"]
AGENT_ROLES: tuple[str, ...] = (
    "research",
    "finance",
    "coding",
    "media",
    "scraping",
    "data",
    "agent-worker",
    "kaspa-node",
)


PricingMode = Literal["flat", "metered"]
MeteringUnit = Literal["request_kb", "response_kb", "second"]
METERED_MAX_UNITS = 1_000_000
PricePerUnitKas = Annotated[Decimal, Field(gt=0, le=Decimal(1000), max_digits=12, decimal_places=8)]
MaxUnitsPerCall = Annotated[int, Field(strict=True, ge=1, le=METERED_MAX_UNITS)]


def kas_to_sompi_exact(value: Decimal) -> int:
    return int(value * SOMPI_PER_KAS)


def _unique_roles(value: list[AgentRole] | None) -> list[AgentRole] | None:
    if value is not None and len(set(value)) != len(value):
        raise ValueError("agent_roles must not contain duplicates")
    return value


def _default_methods() -> list[HttpMethod]:
    return ["GET"]


# kasgate-private-402-v1: X25519 public key, 64 lowercase hex (32 bytes).
def _reject_low_order_pubkey(value: str) -> str:
    if is_low_order_x25519(bytes.fromhex(value)):
        raise ValueError("private_pubkey is a low-order X25519 point")
    return value


PrivatePubkey = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$"), AfterValidator(_reject_low_order_pubkey)]


class EndpointCreate(StrictModel):
    listing_type: ListingType = "api"
    agent: AgentDetails | None = None
    visibility: Visibility | None = None
    name: str = Field(min_length=1, max_length=120)
    slug: Annotated[str, Field(pattern=SLUG_RE)] | None = None
    description: str | None = Field(default=None, max_length=2000)
    category: str | None = Field(default=None, max_length=60)
    agent_roles: list[AgentRole] = Field(default_factory=list, max_length=len(AGENT_ROLES))
    """CONTRACT v2.14: capability tags (research, finance, coding, media, scraping, data, agent-worker)."""
    pricing_mode: PricingMode = "flat"
    """CONTRACT v2.15: "metered" bills actual units from the prepaid balance, up to max_units_per_call."""
    unit: MeteringUnit | None = None
    price_per_unit_kas: PricePerUnitKas | None = None
    max_units_per_call: MaxUnitsPerCall | None = None
    upstream_url: HttpUrl | None = None
    upstream_headers: dict[str, str] = Field(default_factory=dict, max_length=20)
    price_currency: PriceCurrency = PriceCurrency.KAS
    price_sompi: Sompi | None = None
    price_usd_micros: UsdMicros | None = None
    allowed_methods: list[HttpMethod] = Field(default_factory=_default_methods, min_length=1, max_length=5)
    is_public_listed: bool = False
    prepaid_only: bool = False
    """CONTRACT v2.11: paid only from a prepaid balance; a KAS price may then be below the 0.6 KAS on-chain minimum."""
    channels_enabled: bool = False
    """kasgate-channels-v1: opt this endpoint into covenant-channel payments (also requires CHANNELS_ENABLED)."""
    channel_price_sompi: ChannelPriceSompi | None = None
    """KasRelay P3 c2: optional lower voucher increment for channel payers; null = use price_sompi. A strict integer,
    at least MIN_CHANNEL_PRICE_SOMPI (0.41 KAS)."""
    free_trial_calls: FreeTrialCalls = 0
    """CONTRACT v2.12: unpaid calls each buyer key gets on this endpoint (0 = no free trial)."""
    trial_daily_cap: TrialDailyCap = TRIAL_DAILY_CAP_DEFAULT
    """CONTRACT v2.12: total free trial calls this endpoint serves per UTC day, across all buyers."""
    prepaid_expiry_days: PrepaidExpiryDays | None = None
    """CONTRACT v2.13: prepaid credit bought through this endpoint expires this many days after the latest deposit;
    None = use the merchant default (`MerchantRead.prepaid_expiry_days`)."""
    private_402_enabled: bool = False
    """kasgate-private-402-v1 (testnet-10): encrypted request/response bodies; needs both keys below."""
    private_pubkey: PrivatePubkey | None = None
    """The seller's X25519 public key (64 lowercase hex). The private key never leaves the seller."""
    private_hd_xpub: str | None = None
    """Account-level (m/44'/111111'/0') watch-only kpub/ktub; checked on save (422 private_hd_xpub_invalid)."""

    @model_validator(mode="before")
    @classmethod
    def _agent_input(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if value.get("listing_type", "api") != "agent":
            if value.get("agent") is not None or value.get("visibility") is not None:
                raise ValueError("agent and visibility apply to agent listings only")
            if value.get("upstream_url") is None:
                raise ValueError("upstream_url is required")
            if value.get("visibility", "missing") is None:
                raise ValueError("visibility cannot be null")
            return value
        data = dict(value)
        agent = AgentDetails.model_validate(data.get("agent"))
        data["agent"] = agent
        for key in ("name", "category", "description"):
            if key in data and data[key] != getattr(agent, key):
                raise ValueError(f"{key} and agent.{key} conflict")
            data[key] = getattr(agent, key)
        visibility = data.get("visibility")
        if "visibility" in data and visibility is None:
            raise ValueError("visibility cannot be null")
        if visibility is not None:
            public = visibility == "public"
            if "is_public_listed" in data and data["is_public_listed"] != public:
                raise ValueError("visibility and is_public_listed conflict")
            data["is_public_listed"] = public
        if (
            data.get("pricing_mode", "flat") == "flat"
            and data.get("price_currency", PriceCurrency.KAS) == PriceCurrency.KAS
            and data.get("price_sompi") is None
            and data.get("price_usd_micros") is None
        ):
            data["price_sompi"] = AGENT_DEFAULT_PRICE_SOMPI
        return data

    @field_validator("upstream_url")
    @classmethod
    def _url(cls, v: HttpUrl | None) -> HttpUrl | None:
        return None if v is None else _reject_private_host(v)

    @field_validator("agent_roles")
    @classmethod
    def _roles(cls, v: list[AgentRole]) -> list[AgentRole]:
        return _unique_roles(v) or []

    @field_validator("allowed_methods")
    @classmethod
    def _methods(cls, v: list[str]) -> list[str]:
        return sorted(set(v))

    @model_validator(mode="after")
    def _price(self) -> Self:
        if self.pricing_mode == "metered":
            if self.unit is None or self.price_per_unit_kas is None or self.max_units_per_call is None:
                raise ValueError("metered pricing requires unit, price_per_unit_kas and max_units_per_call")
            if self.price_currency is not PriceCurrency.KAS or self.price_usd_micros is not None:
                raise ValueError("metered pricing is priced in KAS only")
            if self.price_sompi is not None:
                raise ValueError("price_sompi is derived from price_per_unit_kas * max_units_per_call; omit it")
            self.prepaid_only = True
            self.price_sompi = kas_to_sompi_exact(self.price_per_unit_kas) * self.max_units_per_call
            check_channel_price_sompi(
                channel_price_sompi=self.channel_price_sompi,
                price_sompi=self.price_sompi,
                price_currency=self.price_currency,
                pricing_mode=self.pricing_mode,
                prepaid_only=self.prepaid_only,
            )
            return self
        if self.unit is not None or self.price_per_unit_kas is not None or self.max_units_per_call is not None:
            raise ValueError("unit, price_per_unit_kas and max_units_per_call require pricing_mode metered")
        if self.price_currency is PriceCurrency.KAS:
            if self.price_sompi is None:
                raise ValueError("price_sompi is required when price_currency is KAS")
            if self.price_usd_micros is not None:
                raise ValueError("price_usd_micros must be omitted when price_currency is KAS")
            if not self.prepaid_only:
                check_on_chain_price(self.price_sompi)
        else:
            if self.price_usd_micros is None:
                raise ValueError("price_usd_micros is required when price_currency is USD")
            if self.price_sompi is not None:
                raise ValueError("price_sompi must be omitted when price_currency is USD")
        check_channel_price_sompi(
            channel_price_sompi=self.channel_price_sompi,
            price_sompi=self.price_sompi,
            price_currency=self.price_currency,
            pricing_mode=self.pricing_mode,
            prepaid_only=self.prepaid_only,
        )
        return self


class EndpointUpdate(StrictModel):
    listing_type: ListingType | None = None
    agent: AgentUpdate | None = None
    visibility: Visibility | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    category: str | None = Field(default=None, max_length=60)
    agent_roles: list[AgentRole] | None = Field(default=None, max_length=len(AGENT_ROLES))
    unit: MeteringUnit | None = None
    price_per_unit_kas: PricePerUnitKas | None = None
    max_units_per_call: MaxUnitsPerCall | None = None
    upstream_url: HttpUrl | None = None
    upstream_headers: dict[str, str] | None = Field(default=None, max_length=20)
    price_currency: PriceCurrency | None = None
    price_sompi: Sompi | None = None
    price_usd_micros: UsdMicros | None = None
    allowed_methods: list[HttpMethod] | None = Field(default=None, min_length=1, max_length=5)
    is_active: bool | None = None
    is_public_listed: bool | None = None
    prepaid_only: bool | None = None
    channels_enabled: bool | None = None
    """kasgate-channels-v1: opt in or out of covenant-channel payments for this endpoint."""
    channel_price_sompi: ChannelPriceSompi | None = None
    """KasRelay P3 c2: set or clear (null) the channel increment; already-open channels keep their snapshot. A strict
    integer, at least MIN_CHANNEL_PRICE_SOMPI (0.41 KAS)."""
    free_trial_calls: FreeTrialCalls | None = None
    trial_daily_cap: TrialDailyCap | None = None
    prepaid_expiry_days: PrepaidExpiryDays | None = None
    """CONTRACT v2.13: send null to fall back to the merchant default."""
    private_402_enabled: bool | None = None
    private_pubkey: PrivatePubkey | None = None
    """kasgate-private-402-v1: set or clear (null; refused while Private 402 is enabled)."""
    private_hd_xpub: str | None = None
    """kasgate-private-402-v1: set or clear (null; refused while Private 402 is enabled)."""

    @field_validator("upstream_url")
    @classmethod
    def _url(cls, v: HttpUrl | None) -> HttpUrl | None:
        return None if v is None else _reject_private_host(v)

    @field_validator("agent_roles")
    @classmethod
    def _roles(cls, v: list[AgentRole] | None) -> list[AgentRole] | None:
        return _unique_roles(v)

    @field_validator("allowed_methods")
    @classmethod
    def _methods(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else sorted(set(v))

    @model_validator(mode="after")
    def _price(self) -> Self:
        if self.price_sompi is not None and self.price_usd_micros is not None:
            raise ValueError("set only one of price_sompi or price_usd_micros")
        if self.price_currency is PriceCurrency.KAS:
            if self.price_usd_micros is not None:
                raise ValueError("price_usd_micros must be omitted when price_currency is KAS")
        elif self.price_currency is PriceCurrency.USD and self.price_sompi is not None:
            raise ValueError("price_sompi must be omitted when price_currency is USD")
        # The route re-checks the merged row: a sub-minimum price is only valid on a prepaid-only endpoint.
        if self.price_sompi is not None and self.prepaid_only is not True:
            check_on_chain_price(self.price_sompi)
        if self.channel_price_sompi is not None and (
            self.price_sompi is not None or self.price_currency is not None or self.prepaid_only is True
        ):
            check_channel_price_sompi(
                channel_price_sompi=self.channel_price_sompi,
                price_sompi=self.price_sompi,
                price_currency=self.price_currency or PriceCurrency.KAS,
                pricing_mode="flat",
                prepaid_only=self.prepaid_only is True,
            )
        return self


class EndpointRead(ReadModel):
    listing_type: ListingType = "api"
    agent: AgentRead | None = Field(default=None, exclude_if=lambda value: value is None)
    visibility: Visibility | None = Field(default=None, exclude_if=lambda value: value is None)
    id: uuid.UUID
    merchant_id: uuid.UUID
    slug: str
    name: str
    description: str | None
    category: str | None
    agent_roles: list[str] = Field(default_factory=list)
    pricing_mode: str = "flat"
    unit: str | None = None
    price_per_unit_sompi: int | None = None
    max_units_per_call: int | None = None
    upstream_url: str
    price_currency: PriceCurrency
    price_sompi: int | None
    price_usd_micros: int | None
    allowed_methods: list[str]
    is_active: bool
    is_public_listed: bool
    prepaid_only: bool = False
    channels_enabled: bool = False
    """kasgate-channels-v1: whether this endpoint accepts channel vouchers (also requires CHANNELS_ENABLED)."""
    channel_price_sompi: int | None = None
    """KasRelay P3 c2: stored channel increment; null means channel payers use price_sompi."""
    free_trial_calls: int = 0
    trial_daily_cap: int = TRIAL_DAILY_CAP_DEFAULT
    prepaid_expiry_days: int | None = None
    private_402_enabled: bool = False
    private_pubkey: str | None = None
    private_hd_xpub: str | None = None
    created_at: datetime
    updated_at: datetime
    node_health: "NodeHealth | None" = None
    """kasrelay-v1: same object as on catalog/directory entries for kaspa-node endpoints; null otherwise."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def price_kas(self) -> str | None:
        return None if self.price_sompi is None else sompi_to_kas(self.price_sompi)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def price_per_unit_kas(self) -> str | None:
        return None if self.price_per_unit_sompi is None else sompi_to_kas(self.price_per_unit_sompi)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def price_usd(self) -> str | None:
        return None if self.price_usd_micros is None else usd_micros_to_usd(self.price_usd_micros)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def proxy_url(self) -> str | None:
        if self.listing_type == "agent" and not self.upstream_url:
            return None
        return f"{get_settings().public_base_url}{PROXY_PATH_PREFIX}/{self.slug}"


# ---------------------------------------------------------------- OpenAPI import

OPENAPI_MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
OPENAPI_MAX_OPERATIONS = 500
OPENAPI_MAX_PATH_LENGTH = 512
OPENAPI_PREVIEW_TEXT_LENGTH = 200


class OpenApiImportSelection(StrictModel):
    """One operation to create, addressed by its stable key (method + path exactly as in the document).

    A row override is in the import's default_price_currency: price_sompi for KAS imports, price_usd_micros for
    USD imports. The request rejects an override in the other currency.
    """

    method: HttpMethod
    path: str = Field(min_length=1, max_length=OPENAPI_MAX_PATH_LENGTH)
    price_sompi: Sompi | None = Field(default=None, description="Per-operation override of default_price_sompi.")
    price_usd_micros: UsdMicros | None = Field(
        default=None, description="Per-operation override of default_price_usd_micros."
    )
    channel_price_sompi: int | None = Field(
        default=None,
        description="Ignored: OpenAPI import always leaves channel_price_sompi null (KasRelay Phase 3 c2).",
    )

    @field_validator("method", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("price_sompi")
    @classmethod
    def _price(cls, v: int | None) -> int | None:
        if v is not None:
            compute_fee_split(v)
        return v


def _price_error(loc: tuple[str | int, ...], message: str) -> InitErrorDetails:
    return InitErrorDetails(type=PydanticCustomError("value_error", message), loc=loc, input=None)


class OpenApiImportRequest(StrictModel):
    """POST /v1/endpoints/import body. Exactly one of spec_text / spec_url.

    mode="preview" lists the operations and creates nothing; mode="create" creates one endpoint per selection
    in a single transaction (all-or-nothing). Prices follow EndpointCreate: default_price_currency KAS (the default)
    needs default_price_sompi and no USD fields; USD needs default_price_usd_micros and no sompi fields.
    """

    mode: Literal["preview", "create"]
    spec_text: str | None = Field(default=None, min_length=1, description="OpenAPI 3.0/3.1 document, JSON or YAML.")
    spec_url: HttpUrl | None = Field(
        default=None, description="Public http(s) URL the gateway fetches the document from."
    )
    upstream_base_url: HttpUrl
    default_price_currency: PriceCurrency = PriceCurrency.KAS
    default_price_sompi: Sompi | None = None
    default_price_usd_micros: UsdMicros | None = None
    upstream_headers: dict[str, str] = Field(default_factory=dict, max_length=20)
    category: str | None = Field(default=None, max_length=60)
    is_public_listed: bool = False
    channel_price_sompi: int | None = Field(
        default=None,
        description="Ignored: OpenAPI import always leaves channel_price_sompi null (KasRelay Phase 3 c2).",
    )
    free_trial_calls: FreeTrialCalls = 0
    """CONTRACT v2.12: free trial calls per buyer key on every imported endpoint (0 = none)."""
    selections: list[OpenApiImportSelection] | None = Field(
        default=None, min_length=1, max_length=OPENAPI_MAX_OPERATIONS
    )

    @field_validator("spec_url", "upstream_base_url")
    @classmethod
    def _url(cls, v: HttpUrl | None) -> HttpUrl | None:
        return None if v is None else _reject_private_host(v)

    @field_validator("default_price_sompi")
    @classmethod
    def _price(cls, v: int | None) -> int | None:
        if v is not None:
            compute_fee_split(v)
        return v

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if (self.spec_text is None) == (self.spec_url is None):
            raise ValueError("provide exactly one of spec_text or spec_url")
        if self.mode == "create" and not self.selections:
            raise ValueError("mode 'create' needs at least one selection")
        if self.mode == "preview" and self.selections is not None:
            raise ValueError("selections are only accepted with mode 'create'")
        if self.selections is not None:
            keys = [(item.method, item.path) for item in self.selections]
            if len(set(keys)) != len(keys):
                raise ValueError("each operation may be selected only once")
        self._check_prices()
        return self

    def _check_prices(self) -> None:
        errors: list[InitErrorDetails] = []
        if self.default_price_currency is PriceCurrency.KAS:
            if self.default_price_sompi is None:
                errors.append(
                    _price_error(("default_price_sompi",), "default_price_sompi is required when price currency is KAS")
                )
            if self.default_price_usd_micros is not None:
                errors.append(
                    _price_error(
                        ("default_price_usd_micros",),
                        "default_price_usd_micros must be omitted when default_price_currency is KAS",
                    )
                )
            wrong_field, wrong_message = "price_usd_micros", "price_usd_micros must be omitted in a KAS-priced import"
        else:
            if self.default_price_usd_micros is None:
                errors.append(
                    _price_error(
                        ("default_price_usd_micros",),
                        "default_price_usd_micros is required when default_price_currency is USD",
                    )
                )
            if self.default_price_sompi is not None:
                errors.append(
                    _price_error(
                        ("default_price_sompi",),
                        "default_price_sompi must be omitted when default_price_currency is USD",
                    )
                )
            wrong_field, wrong_message = "price_sompi", "price_sompi must be omitted in a USD-priced import"
        for index, item in enumerate(self.selections or []):
            if getattr(item, wrong_field) is not None:
                errors.append(_price_error(("selections", index, wrong_field), wrong_message))
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)

    def default_price(self) -> tuple[PriceCurrency, int]:
        """(currency, amount) of the default: sompi for KAS, micro-dollars for USD."""
        if self.default_price_currency is PriceCurrency.USD:
            assert self.default_price_usd_micros is not None  # noqa: S101 - enforced by _check_prices
            return PriceCurrency.USD, self.default_price_usd_micros
        assert self.default_price_sompi is not None  # noqa: S101 - enforced by _check_prices
        return PriceCurrency.KAS, self.default_price_sompi

    def row_price(self, selection: OpenApiImportSelection) -> tuple[PriceCurrency, int]:
        """(currency, amount) for one selection: its override in the import currency, else the default."""
        currency, amount = self.default_price()
        override = selection.price_usd_micros if currency is PriceCurrency.USD else selection.price_sompi
        return currency, amount if override is None else override


class OpenApiOperationPreview(BaseModel):
    key: str = Field(description="Stable operation key: '<METHOD> <path>'.")
    method: str
    path: str
    operation_id: str | None
    summary: str | None
    path_params: list[str]
    importable: bool
    skip_reason: str | None
    slug: str | None = Field(description="Slug the endpoint would get if created now (deterministic).")
    upstream_url: str | None = Field(description="Upstream URL: base URL + the path up to the first {param} segment.")
    proxy_path: str | None = Field(description="Buyer route, e.g. /p/{slug}/{petId}; path params are the suffix.")
    proxy_url: str | None
    price_currency: PriceCurrency
    price_sompi: int | None = Field(description="Default KAS price; null when price_currency is USD.")
    price_usd_micros: int | None = Field(description="Default USD price in micro-dollars; null when KAS.")


class OpenApiImportPreview(BaseModel):
    mode: Literal["preview"] = "preview"
    openapi_version: str
    title: str | None
    api_version: str | None
    servers: list[str]
    operation_count: int
    importable_count: int
    default_price_currency: PriceCurrency
    default_price_sompi: int | None
    default_price_usd_micros: int | None
    min_price_sompi: int
    operations: list[OpenApiOperationPreview]


class OpenApiImportCreated(BaseModel):
    mode: Literal["create"] = "create"
    created_count: int
    created: list[EndpointRead]


# ---------------------------------------------------------------- analytics & tax


class SettlementRead(ReadModel):
    id: uuid.UUID
    tx_id: str
    endpoint_id: uuid.UUID
    merchant_id: uuid.UUID
    network: str
    payment_scheme: PaymentScheme
    payer_address: str | None
    merchant_address: str
    treasury_address: str | None
    """None on kaspa-exact-v2 settlements: that path has no treasury output (no platform fee during the beta)."""
    amount_sompi: int
    merchant_amount_sompi: int
    fee_amount_sompi: int
    kas_usd_rate: Decimal | None
    usd_value_at_settlement: Decimal | None
    status: SettlementStatus
    failure_reason: str | None
    request_method: str
    request_path: str
    upstream_status_code: int | None
    payment_nonce: str | None
    """Challenge nonce (kaspa-exact-v1, k402 internal); None on kaspa-exact-v2 settlements."""
    payment_identifier: str | None
    """kaspa-exact-v2 payment-identifier; None on kaspa-exact-v1 settlements."""
    delivery_attempts: int
    created_at: datetime
    settled_at: datetime | None


class DailyRevenue(BaseModel):
    day: date
    call_count: int
    gross_sompi: int
    merchant_sompi: int
    fee_sompi: int
    usd_value: Decimal


class EndpointRevenue(BaseModel):
    endpoint_id: uuid.UUID
    slug: str
    name: str
    call_count: int
    merchant_sompi: int
    usd_value: Decimal


class MerchantAnalytics(BaseModel):
    merchant_id: uuid.UUID
    network: KaspaNetwork
    period_start: datetime
    period_end: datetime
    total_calls: int
    gross_sompi: int
    merchant_sompi: int
    fee_sompi: int
    usd_value: Decimal
    daily: list[DailyRevenue]
    by_endpoint: list[EndpointRevenue]


TAX_CSV_COLUMNS: tuple[str, ...] = (
    "settled_at_utc",
    "tx_id",
    "network",
    "endpoint_slug",
    "payer_address",
    "gross_kas",
    "merchant_kas",
    "platform_fee_kas",
    "kas_usd_rate",
    "usd_value_at_settlement",
)


class TaxReportRow(BaseModel):
    settled_at_utc: datetime
    tx_id: str
    network: str
    endpoint_slug: str
    payer_address: str | None
    gross_kas: str
    merchant_kas: str
    platform_fee_kas: str
    kas_usd_rate: Decimal | None
    usd_value_at_settlement: Decimal | None

    def as_csv_row(self) -> list[str]:
        data = self.model_dump(mode="json")
        return ["" if data[c] is None else str(data[c]) for c in TAX_CSV_COLUMNS]


# ---------------------------------------------------------------- public directory


class Reputation(StrictModel):
    """kasgate-reputation-v1: `score` is null ("new") until 5 distinct payers and 20 counted calls."""

    score: int | None = Field(ge=0, le=100)
    success_rate: float | None = Field(ge=0, le=1)
    paid_calls_30d: int = Field(ge=0)
    distinct_payers_30d: int = Field(ge=0)
    tenure_days: int = Field(ge=0)
    updated_at: datetime


class NodeHealth(StrictModel):
    """kasrelay-v1: all fields null = not checked yet; a failed check leaves is_synced and latency_ms null."""

    is_synced: bool | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    uptime_24h: float | None = Field(default=None, ge=0, le=1)
    last_checked_at: datetime | None = None


class SellerInfo(StrictModel):
    display_name: str
    reputation: Reputation


class ReputationThresholds(StrictModel):
    """Minimum counted paid activity in the 30-day reputation window before a listing is no longer new."""

    min_paid_calls_30d: int = Field(default=MIN_COUNTED_CALLS_FOR_SCORE, ge=0)
    min_distinct_payers_30d: int = Field(default=MIN_DISTINCT_PAYERS_FOR_SCORE, ge=0)
    min_calls_per_distinct_payer: int = Field(default=MIN_CALLS_FOR_DISTINCT_PAYER, ge=0)


class ListingReputationStats(BaseModel):
    """Public listing stats copied from the endpoint's seller_reputation snapshot; no per-user data."""

    reputation: Reputation
    paid_calls_30d: int = Field(
        default=0,
        ge=0,
        description="Counted real paid calls to this endpoint in the 30 days before the reputation snapshot.",
    )
    success_rate_30d: float | None = Field(
        default=None,
        ge=0,
        le=1,
        description="Share of paid_calls_30d with an upstream status below 500; null when there are no counted calls.",
    )
    is_new: bool = Field(
        default=True,
        description="True when paid_calls_30d or distinct_payers_30d is below reputation_thresholds.",
    )
    reputation_thresholds: ReputationThresholds = Field(default_factory=ReputationThresholds)

    @model_validator(mode="after")
    def _derive_listing_reputation_stats(self) -> Self:
        rep = self.reputation
        self.paid_calls_30d = rep.paid_calls_30d
        self.success_rate_30d = None if rep.paid_calls_30d == 0 else rep.success_rate
        self.is_new = (
            rep.paid_calls_30d < MIN_COUNTED_CALLS_FOR_SCORE or rep.distinct_payers_30d < MIN_DISTINCT_PAYERS_FOR_SCORE
        )
        self.reputation_thresholds = ReputationThresholds()
        return self


class DirectoryEntry(ListingReputationStats):
    listing_type: ListingType = "api"
    agent: AgentRead | None = Field(default=None, exclude_if=lambda value: value is None)
    visibility: Visibility | None = Field(default=None, exclude_if=lambda value: value is None)
    chargeable: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    """For agent listings: whether the agent has an upstream and accepts paid calls."""
    slug: str
    name: str
    description: str | None
    category: str | None
    agent_roles: list[str] = Field(default_factory=list)
    node_health: NodeHealth | None = None
    merchant_display_name: str
    pay_to: str
    price_currency: PriceCurrency
    price_sompi: int | None
    price_kas: str | None
    price_usd_micros: int | None
    price_usd: str | None
    allowed_methods: list[str]
    proxy_url: str
    input_schema: dict[str, object] | None = None
    """JSON Schema of the listing's query parameters; never null in responses (built in schema or fallback)."""
    maxTimeoutSeconds: Annotated[int, Field(gt=0)] | None = None
    bazaar: dict[str, Any] | None = None
    example_url: str | None = None
    """Working sample call URL on this deployment's network; never null in responses."""
    prepaid_only: bool = False
    """CONTRACT v2.11: payable only from a prepaid balance (kasgate-prepaid-v1); the price may be below the
    0.6 KAS on-chain minimum and the 402 carries no kaspa-exact-v1 terms."""
    free_trial_calls: int = 0
    """CONTRACT v2.12: free trial calls per buyer key (kasgate-trial-v1); 0 = none."""
    seller: SellerInfo
    channel_price_sompi: int | None = None
    """Effective channel increment when the endpoint is channel-eligible, otherwise null (KasRelay P3 c2)."""
    private402: Private402Metadata | None = Field(default=None, exclude_if=lambda value: value is None)
    """kasgate-private-402-v1: the seller key when Private 402 is enabled; omitted (never null) otherwise."""
    pay_to_mode: Literal["static", "per_request_402"] = "static"
    """'per_request_402' when Private 402 is enabled (always pay the payTo of the live 402 challenge), otherwise
    'static' (pay_to / the merchant address published by the listing)."""
    price_updated_at: str | None = None
    previous_price_sompi: int | None = None
    price_spike_warning: bool = False
    circuit_broken: bool = False
    circuit_broken_until: str | None = None
    reputation_score: int = Field(default=100, ge=0, le=100)
    dispute_count_30d: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _hide_profile_agent_payment_details(self) -> Self:
        if self.listing_type == "agent" and self.chargeable is False:
            self.price_sompi = None
            self.price_kas = None
            self.price_usd_micros = None
            self.price_usd = None
            self.channel_price_sompi = None
            self.example_url = None
            self.previous_price_sompi = None
            self.free_trial_calls = 0
            self.price_spike_warning = False
            self.bazaar = None
            self.maxTimeoutSeconds = None
        return self


class DirectoryManifest(BaseModel):
    manifest_version: Literal[1] = 1
    x402_version: Literal[2] = 2
    scheme: Literal["kaspa-exact-v1"] = "kaspa-exact-v1"
    asset: Literal["KAS"] = "KAS"
    network: KaspaNetwork
    gateway_base_url: str
    platform_fee_bps: int = X402_FEE_BPS_V2
    min_output_sompi: int
    generated_at: datetime
    endpoints: list[DirectoryEntry]


KasRelayHealthStatus = Literal["Synced", "Syncing", "Down", "Unknown"]
KasRelayPaymentMode = Literal["on_chain", "prepaid", "channel_voucher"]


class KasRelayNodeHealthSummary(StrictModel):
    """Live health summary for a KasRelay node in `/.well-known/kasrelay.json`."""

    status: KasRelayHealthStatus
    is_synced: bool | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    uptime_24h: float | None = Field(default=None, ge=0, le=1)
    last_checked_at: datetime | None = None


class KasRelayManifestNode(BaseModel):
    """One active public `kaspa-node` KasRelay route advertised by `GET /.well-known/kasrelay.json`."""

    slug: str
    name: str
    description: str | None
    proxy_url: str
    pay_to: str
    price_currency: PriceCurrency
    price_sompi: int | None
    price_kas: str | None
    price_usd_micros: int | None
    price_usd: str | None
    channel_price_sompi: int | None = None
    fee_bps: int = KASRELAY_FEE_BPS
    min_fee_sompi: int = FEE_MIN_SOMPI
    settlement_route: Literal["direct-l1", "vault"]
    payment_modes: list[KasRelayPaymentMode]
    allowed_methods: list[str]
    prepaid_only: bool = False
    free_trial_calls: int = 0
    health: KasRelayNodeHealthSummary
    reputation: Reputation
    seller: SellerInfo
    private402: Private402Metadata | None = Field(default=None, exclude_if=lambda value: value is None)
    price_updated_at: str | None = None
    previous_price_sompi: int | None = None
    price_spike_warning: bool = False
    circuit_broken: bool = False
    circuit_broken_until: str | None = None
    reputation_score: int = Field(default=100, ge=0, le=100)
    dispute_count_30d: int = Field(default=0, ge=0)


class KasRelayManifest(BaseModel):
    """Machine-readable discovery manifest served at `GET /.well-known/kasrelay.json`."""

    schema_version: Literal["kasrelay-manifest-v1"] = "kasrelay-manifest-v1"
    network: KaspaNetwork
    gateway_base_url: str
    platform_fee_bps: int = KASRELAY_FEE_BPS
    min_fee_sompi: int = FEE_MIN_SOMPI
    min_vault_close_sompi: int = MIN_VAULT_CLOSE_SOMPI
    generated_at: datetime
    nodes: list[KasRelayManifestNode]


class RpcWorkerStatus(BaseModel):
    """One gateway worker's Kaspa RPC state, as published for /healthz."""

    worker_id: str
    pid: int
    rpc_active_url: str | None = None
    """Role label of the pinned node in use: "primary" or "fallback1" to "fallback4" (null = public Resolver)."""
    rpc_using_fallback: bool = False
    rpc_failover_count: int = 0
    rpc_last_failover_at: str | None = None
    rpc_same_node_reconnect_count: int = 0
    kaspa_rpc: bool = False
    node_synced: bool | None = None
    updated_at: str


class HealthStatus(BaseModel):
    status: Literal["ok", "degraded"]
    network: KaspaNetwork
    database: bool
    redis: bool
    kaspa_rpc: bool
    node_network_ok: bool | None = None
    """The node's get_server_info networkId equals KASPA_NETWORK (None while not connected / unknown)."""
    node_synced: bool | None = None
    """The node's get_server_info isSynced (None while unknown); anything but True degrades the status."""
    node_utxo_index: bool | None = None
    """The node's get_server_info hasUtxoIndex (None while unknown); anything but True degrades the status."""
    virtual_daa_score: int | None = None
    """The node's virtual DAA score at the last handshake / health poll (None while unknown)."""
    rpc_configured_nodes: int = 0
    """Pinned wRPC URLs (KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS); 0 = the public Resolver (testnet-10 only)."""
    rpc_active_url: str | None = None
    """The pinned node in use as a role label: "primary" or "fallback1" to "fallback4" (null = public Resolver). Never a
    URL, hostname, path or credential."""
    rpc_using_fallback: bool = False
    """True while the gateway runs on a fallback node instead of the primary KASPA_RPC_URL."""
    rpc_failover_count: int = 0
    """Failovers since the gateway started (a failback to the primary is not counted)."""
    rpc_last_failover_at: str | None = None
    """ISO 8601 UTC time of the last failover (None = none since start)."""
    rpc_quorum_nodes: int = 1
    """Nodes that must agree before a Kaspa L1 payment is marked paid (1 = the active node alone)."""
    rpc_workers: list[RpcWorkerStatus] = Field(default_factory=list)
    """Kaspa RPC state of every live gateway worker (role labels only, never a URL)."""
    rpc_workers_complete: bool = False
    """False when the shared worker state could not be read; rpc_workers then lists only the answering worker."""
    rpc_failover_count_total: int = 0
    """Sum of rpc_failover_count over the reported workers."""
    rpc_same_node_reconnect_count: int = 0
    """Same node reconnects after a failed health poll in the answering worker."""
    rpc_same_node_reconnect_count_total: int = 0
    """Sum of same node reconnects over the reported workers."""


# ---------------------------------------------------------------- public agent catalog (additive to /v1/directory)


class CatalogEndpoint(ListingReputationStats, StrictModel):
    """Public, machine-readable listing of one merchant-listed endpoint.

    `input_schema` is the JSON Schema of the listing's query parameters: the merchant supplied schema when one is
    stored, otherwise the built in schema for a KasGate feed, otherwise a permissive fallback object schema. It is
    never null and never populated from upstream headers or other secrets. `example_url` is a working sample call
    URL on this deployment's network.

    The catalog does not live-convert USD prices. `price_sompi` / `price_kas` are set for KAS endpoints
    and null for USD endpoints; `price_usd_micros` / `price_usd` are the inverse. Buyers get the payable
    sompi amount from GET /v1/quote/{slug} or the 402 challenge.
    """

    listing_type: ListingType = "api"
    agent: AgentRead | None = Field(default=None, exclude_if=lambda value: value is None)
    visibility: Visibility | None = Field(default=None, exclude_if=lambda value: value is None)
    chargeable: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    """For agent listings: whether the agent has an upstream and accepts paid calls."""
    slug: str
    name: str
    description: str | None
    category: str | None = None
    agent_roles: list[str] = Field(default_factory=list)
    node_health: NodeHealth | None = None
    pricing_mode: str = "flat"
    unit: str | None = None
    price_per_unit_kas: str | None = None
    max_units_per_call: int | None = None
    methods: list[str]
    price_currency: PriceCurrency
    price_sompi: int | None
    price_kas: str | None
    price_usd_micros: int | None
    price_usd: str | None
    network: KaspaNetwork
    schemes: list[str]
    paid_url: str
    input_schema: dict[str, object] | None = None
    maxTimeoutSeconds: Annotated[int, Field(gt=0)] | None = None
    bazaar: dict[str, Any] | None = None
    example_url: str | None = None
    prepaid_only: bool = False
    free_trial_calls: int = 0
    seller: SellerInfo
    channel_price_sompi: int | None = None
    """Effective channel increment when the endpoint is channel-eligible, otherwise null (KasRelay P3 c2)."""
    private402: Private402Metadata | None = Field(default=None, exclude_if=lambda value: value is None)
    """kasgate-private-402-v1: the seller key when Private 402 is enabled; omitted (never null) otherwise."""
    pay_to_mode: Literal["static", "per_request_402"] = "static"
    """'per_request_402' when Private 402 is enabled (always pay the payTo of the live 402 challenge), otherwise
    'static' (pay_to / the merchant address published by the listing)."""

    @model_validator(mode="after")
    def _hide_profile_agent_payment_details(self) -> Self:
        if self.listing_type == "agent" and self.chargeable is False:
            self.price_sompi = None
            self.price_kas = None
            self.price_usd_micros = None
            self.price_usd = None
            self.channel_price_sompi = None
            self.example_url = None
            self.price_per_unit_kas = None
            self.free_trial_calls = 0
            self.schemes = []
            self.bazaar = None
            self.maxTimeoutSeconds = None
        return self


class ReceiptPubkey(StrictModel):
    """One published kasgate-receipt-v1 verification key; `key_id` equals `pubkey`."""

    key_id: str
    pubkey: str
    valid_from: str
    valid_until: str | None = None


class CatalogPage(StrictModel):
    catalog_version: Literal[1] = 1
    x402_version: Literal[2] = 2
    scheme: Literal["kaspa-exact-v1"] = "kaspa-exact-v1"
    asset: Literal["KAS"] = "KAS"
    network: KaspaNetwork
    gateway_base_url: str
    items: list[CatalogEndpoint]
    next_cursor: str | None = None
    limit: int
    receipt_signing_pubkey: str | None = None
    receipt_signing_pubkeys: list[ReceiptPubkey] | None = None


# ---------------------------------------------------------------- prepaid credit (CONTRACT v2.11)

# A balance or running total in sompi as a decimal string; unlike SompiStr it may be "0".
BalanceSompiStr = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,17})$")]


class PrepaidDepositQuoteRequest(StrictModel):
    """Ask for a nonce-bound kaspa-exact-v1 challenge that funds a prepaid balance at the endpoint's merchant.

    `amount_sompi` is the deposit TOTAL (both outputs). It must pass `compute_fee_split` (>= 0.6 KAS); the credit
    posted to the balance is the merchant share (output 0), never the treasury fee (output 1).
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    slug: Annotated[str, Field(pattern=SLUG_RE)]
    payer_address: str
    amount_sompi: Sompi

    @field_validator("payer_address")
    @classmethod
    def _payer(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @field_validator("amount_sompi")
    @classmethod
    def _amount(cls, v: int) -> int:
        check_on_chain_price(v)
        return v


class PrepaidDepositQuote(BaseModel):
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    deposit_sompi: SompiStr
    fee_sompi: SompiStr
    credit_sompi: SompiStr
    required: PaymentRequired
    """Pay these terms (outputs 0 merchant, 1 treasury, payload kasgate:v1:<nonce>, payerProof) and POST the
    PAYMENT-SIGNATURE to deposit_url. Valid until required.expiresAt."""
    deposit_url: str


class PrepaidDepositReceipt(BaseModel):
    deposit_id: uuid.UUID
    tx_id: str
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    deposit_sompi: SompiStr
    fee_sompi: SompiStr
    credit_sompi: SompiStr
    created_at: datetime


IDEMPOTENCY_KEY_RE: Final = r"^[A-Za-z0-9._:-]{8,128}$"


class PrepaidFundAndPayRequest(StrictModel):
    """One-step prepaid fund-and-pay: settle a quoted deposit and execute the first signed prepaid debit atomically.

    `path` is the exact proxy path to call (e.g. "/p/weather" or "/p/weather/today?city=hanoi").
    `debit_signature` is the depositing key's Schnorr signature over `build_prepaid_debit_message` for that call.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    idempotency_key: Annotated[str, Field(pattern=IDEMPOTENCY_KEY_RE)]
    slug: Annotated[str, Field(pattern=SLUG_RE)]
    method: HttpMethod = "GET"
    path: str = Field(min_length=3, max_length=PREPAID_PATH_MAX_LENGTH)
    body: str | None = None
    headers: dict[str, str] = Field(default_factory=dict, max_length=32)
    debit_nonce: Annotated[str, Field(pattern=NONCE_RE)]
    debit_expires_at: datetime
    debit_signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]

    @field_validator("debit_signature", mode="before")
    @classmethod
    def _normalise_debit_sig(cls, v: object) -> object:
        return normalise_signature(v)

    @field_validator("debit_expires_at", mode="before")
    @classmethod
    def _parse_debit_expires_at(cls, v: object) -> object:
        if isinstance(v, str):
            parsed = datetime.fromisoformat(v)
            if parsed.tzinfo is None:
                raise ValueError("debit_expires_at must include a timezone offset")
            return parsed
        return v

    @model_validator(mode="after")
    def _validate_path_and_body(self) -> Self:
        prefix = f"{PROXY_PATH_PREFIX}/{self.slug}"
        rest = self.path[len(prefix) :]
        if not self.path.startswith(prefix) or (rest and rest[0] not in "/?"):
            raise ValueError(f"path must be {prefix} or start with {prefix}/ or {prefix}?")
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in self.path) or "#" in self.path:
            raise ValueError("path must be printable ASCII without spaces or a fragment (percent-encode it)")
        if ".." in self.path.split("?", 1)[0].split("/"):
            raise ValueError("path must not contain parent directory traversal segments")
        if self.debit_expires_at.tzinfo is None:
            raise ValueError("debit_expires_at must include a timezone offset")
        return self


class PrepaidFundAndPayDebit(BaseModel):
    debit_id: uuid.UUID
    nonce: str
    amount_sompi: SompiStr
    balance_sompi: BalanceSompiStr
    status: Literal["debited", "refunded"]
    charged_sompi: SompiStr | None = None
    units: int | None = None
    unit: str | None = None


class PrepaidFundAndPayUpstream(BaseModel):
    status_code: int
    headers: dict[str, str]
    body: str
    response_sha256: str


class PrepaidFundAndPayResponse(BaseModel):
    idempotency_key: str
    deposit: PrepaidDepositReceipt
    debit: PrepaidFundAndPayDebit
    upstream: PrepaidFundAndPayUpstream | None = None


class PrepaidChallengeRequest(StrictModel):
    """Ask for the debit challenge of ONE prepaid call. `path` is the exact proxy path to be called, including the
    query string if any (e.g. "/p/weather/today?city=hanoi"); `body_hash` is prepaid_body_hash(body)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    slug: Annotated[str, Field(pattern=SLUG_RE)]
    payer_address: str
    method: HttpMethod
    path: str = Field(min_length=3, max_length=PREPAID_PATH_MAX_LENGTH)
    body_hash: Annotated[str, Field(pattern=PREPAID_BODY_HASH_RE)] = PREPAID_EMPTY_BODY_HASH

    @field_validator("payer_address")
    @classmethod
    def _payer(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @model_validator(mode="after")
    def _path(self) -> Self:
        prefix = f"{PROXY_PATH_PREFIX}/{self.slug}"
        rest = self.path[len(prefix) :]
        if not self.path.startswith(prefix) or (rest and rest[0] not in "/?"):
            raise ValueError(f"path must be {prefix} or start with {prefix}/ or {prefix}?")
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in self.path) or "#" in self.path:
            raise ValueError("path must be printable ASCII without spaces or a fragment (percent-encode it)")
        return self


class PrepaidChallenge(BaseModel):
    nonce: str
    message: str
    """Sign exactly this text with the depositing key (kaspa sign_message) and send
    X-KasGate-Prepaid: Base64(JSON{nonce, signature}) on the call."""
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    method: str
    path: str
    body_hash: str
    amount_sompi: SompiStr
    kas_usd_rate: str | None
    balance_sompi: BalanceSompiStr
    expires_at: datetime


class PrepaidDebitHeader(X402Header):
    """Body of the X-KasGate-Prepaid header."""

    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]

    @field_validator("signature", mode="before")
    @classmethod
    def _signature(cls, v: object) -> object:
        return normalise_signature(v)

    @classmethod
    def from_header(cls, value: str) -> Self:
        if not value or len(value) > MAX_PREPAID_HEADER_CHARS:
            raise ValueError("header missing or too large")
        return super().from_header(value)


class PrepaidReceipt(X402Header):
    """Body of the X-KasGate-Prepaid-Receipt response header."""

    debitId: uuid.UUID
    nonce: str
    amountSompi: SompiStr
    balanceSompi: BalanceSompiStr
    status: Literal["debited", "refunded"]
    chargedSompi: SompiStr | None = None
    """CONTRACT v2.15: metered endpoints only. `amountSompi` is the reserved maximum; this is what was kept."""
    units: int | None = None
    unit: str | None = None


class PrepaidBalanceRead(BaseModel):
    """Unsigned public GET /v1/prepaid/balance returns only `spendable_sompi` and `expires_at`; every other field
    is null (including `merchant_id`, `payer_address`, `balance_sompi` and `updated_at`). A buyer-signed read
    (X-KasGate-Balance-Timestamp + X-KasGate-Balance-Signature) and merchant views fill every field."""

    merchant_id: uuid.UUID | None
    payer_address: str | None
    balance_sompi: BalanceSompiStr | None
    deposited_sompi: BalanceSompiStr | None
    debited_sompi: BalanceSompiStr | None
    updated_at: datetime | None
    # CONTRACT v2.13 (null on the unsigned public read)
    refunded_sompi: BalanceSompiStr | None = None
    expired_sompi: BalanceSompiStr | None = None
    refund_hold_sompi: BalanceSompiStr | None = None
    """Set aside by an open refund request: still in the balance, but not spendable.

    Signed-only on the public read.
    """
    spendable_sompi: BalanceSompiStr = "0"
    """What calls can be paid from right now: balance minus the refund hold, or 0 once expired. Public unsigned."""
    expires_at: datetime | None = None
    credited_sompi: BalanceSompiStr | None = None
    """Merchant shares of failed paid calls credited back onto this balance (ledger kind failed_delivery_credit).
    Null on the unsigned public read."""
    # CONTRACT v2.14 (null on the unsigned public read)
    credit_balance_sompi: BalanceSompiStr | None = None
    """Unspent failed-delivery credit inside the balance: spent first by calls, never refundable on-chain."""
    refundable_sompi: BalanceSompiStr | None = None
    """What a refund request may take right now: spendable credit minus the unspent failed-delivery credit."""


class PrepaidDebitRead(ReadModel):
    id: uuid.UUID
    endpoint_id: uuid.UUID
    payer_address: str
    nonce: str
    amount_sompi: SompiStr
    kas_usd_rate: UsdDecimal | None
    usd_value: UsdDecimal | None
    status: Literal["debited", "refunded"]
    request_method: str
    request_path: str
    upstream_status_code: int | None
    created_at: datetime
    refunded_at: datetime | None

    @field_validator("amount_sompi", mode="before")
    @classmethod
    def _sompi(cls, v: object) -> object:
        return str(v) if isinstance(v, int) else v


class PrepaidDepositRead(ReadModel):
    id: uuid.UUID
    tx_id: str
    settlement_id: uuid.UUID
    payer_address: str
    deposit_sompi: SompiStr
    fee_sompi: SompiStr
    credit_sompi: SompiStr
    created_at: datetime

    @field_validator("deposit_sompi", "fee_sompi", "credit_sompi", mode="before")
    @classmethod
    def _sompi(cls, v: object) -> object:
        return str(v) if isinstance(v, int) else v


# ---------------------------------------------------------------- prepaid refunds and expiry (CONTRACT v2.13)


class PrepaidRefundChallengeRequest(StrictModel):
    """Ask for the text to sign to open (`request`) or cancel (`cancel`) a refund of unused prepaid credit, or to
    read this key's refunds including the merchant's reject reasons (`status`).

    `request`: `amount_sompi` is how much to get back (omit it for all refundable credit); `refund_id` must be absent.
    `cancel`: `refund_id` names the open request; `amount_sompi` must be absent.
    `status`: neither `amount_sompi` nor `refund_id`.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    slug: Annotated[str, Field(pattern=SLUG_RE)]
    payer_address: str
    action: PrepaidRefundAction = "request"
    amount_sompi: Sompi | None = None
    refund_id: Annotated[uuid.UUID, Field(strict=False)] | None = None

    @field_validator("payer_address")
    @classmethod
    def _payer(cls, v: str) -> str:
        return validate_kaspa_address(v)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.action == "request" and self.refund_id is not None:
            raise ValueError("refund_id is only used to cancel a refund")
        if self.action == "cancel":
            if self.refund_id is None:
                raise ValueError("refund_id is required to cancel a refund")
            if self.amount_sompi is not None:
                raise ValueError("amount_sompi must be omitted when cancelling a refund")
        if self.action == "status" and (self.amount_sompi is not None or self.refund_id is not None):
            raise ValueError("a status challenge takes neither amount_sompi nor refund_id")
        return self


class PrepaidRefundChallenge(BaseModel):
    nonce: str
    message: str
    """Sign exactly this text with the depositing key (kaspa sign_message) and POST {nonce, signature} to
    /v1/prepaid/refunds (request), /v1/prepaid/refunds/{refund_id}/cancel (cancel) or /v1/prepaid/refunds/status
    (status)."""
    action: PrepaidRefundAction
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    amount_sompi: BalanceSompiStr
    """The refund amount (defaults to refundable when the request omitted amount_sompi); "0" for a status challenge."""
    refund_id: uuid.UUID | None
    expires_at: datetime


class PrepaidRefundSigned(StrictModel):
    """The buyer's signature over a refund challenge."""

    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]

    @field_validator("signature", mode="before")
    @classmethod
    def _signature(cls, v: object) -> object:
        return normalise_signature(v)


class PrepaidRefundRead(ReadModel):
    id: uuid.UUID
    merchant_id: uuid.UUID
    payer_address: str
    amount_sompi: SompiStr
    status: PrepaidRefundStatus
    tx_id: str | None
    reason: str | None
    """The merchant's reject reason. Null in the public GET /refunds/status view; read it with a signed status."""
    last_error: str | None
    """The latest payout problem the gateway saw. Null in the public GET /refunds/status view."""
    created_at: datetime
    updated_at: datetime
    claimed_at: datetime | None
    """When the merchant last claimed it (`paying`). Null in the public view (signed status shows it)."""
    first_claimed_at: datetime | None
    """The first claim; claims are not renewed past it + PREPAID_REFUND_CLAIM_MAX_SECONDS. Null in the public view."""
    hold_until: datetime | None
    """A cancelled refund the merchant had claimed: its amount stays held (not spendable) until then."""
    payout_submitted_at: datetime | None
    paid_at: datetime | None
    resolved_at: datetime | None
    late_paid_from: Literal["cancelled", "rejected"] | None
    """Set when the payout was confirmed after the refund had been cancelled or rejected (it is still recorded)."""
    shortfall_sompi: BalanceSompiStr
    """For a late payout: the part of amount_sompi the balance no longer held (already spent or expired)."""

    @field_validator("amount_sompi", "shortfall_sompi", mode="before")
    @classmethod
    def _sompi(cls, v: object) -> object:
        return str(v) if isinstance(v, int) else v

    def public(self) -> "PrepaidRefundRead":
        """The unsigned public view: no merchant reason, no payout error text, and no claim details (`paying` reads
        as `requested`, claim times are null), so nobody can time a cancel to the moment a claim lapses."""
        hidden: dict[str, object] = {"reason": None, "last_error": None, "claimed_at": None, "first_claimed_at": None}
        if self.status == "paying":
            hidden["status"] = "requested"
        return self.model_copy(update=hidden)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def claim_expires_at(self) -> datetime | None:
        """While `paying`: when the merchant's claim lapses (the buyer may cancel after it). Do not broadcast a payout
        close to this time; renew the claim first (renewals stop at first_claimed_at + the claim maximum)."""
        if self.status != "paying" or self.claimed_at is None:
            return None
        settings = get_settings()
        expires = self.claimed_at + timedelta(seconds=settings.prepaid_refund_claim_ttl_seconds)
        if self.first_claimed_at is not None:
            expires = min(expires, self.first_claimed_at + timedelta(seconds=settings.prepaid_refund_claim_max_seconds))
        return expires

    @computed_field  # type: ignore[prop-decorator]
    @property
    def payout_address(self) -> str:
        """Pay exactly `amount_sompi` to this address (the depositing address). No platform fee applies."""
        return self.payer_address

    @computed_field  # type: ignore[prop-decorator]
    @property
    def payout_payload_hex(self) -> str:
        """Payload every payout transaction must carry (both modes), hex-encoded."""
        return refund_payout_payload(self.id).hex()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def payout_payload(self) -> str:
        """The same payload as text: pass it as KasWare `sendKaspa(..., {payload})`."""
        return refund_payout_payload(self.id).decode("ascii")


class PrepaidRefundPayoutRead(ReadModel):
    """One attempted payout transaction of a refund (every tx_id a merchant posted or the gateway broadcast)."""

    id: uuid.UUID
    refund_id: uuid.UUID
    tx_id: str
    method: Literal["tx_id", "transaction", "scan"]
    status: PrepaidRefundPayoutStatus
    payload_verified: bool
    check_count: int
    last_error: str | None
    next_check_at: datetime
    confirmed_at: datetime | None
    resolved_at: datetime | None
    created_at: datetime


class PrepaidRefundPayout(StrictModel):
    """The merchant's payout of a refund: EITHER the `tx_id` of a payment already broadcast (e.g. KasWare
    `sendKaspa` with the refund payload), OR a signed `transaction` (kaspa Transaction JSON) for the gateway to
    broadcast. Both must carry the payload `kasgate:v1:refund:<refund id hex>`."""

    tx_id: str | None = None
    transaction: str | None = Field(default=None, min_length=2, max_length=MAX_RAW_TX_CHARS)

    @field_validator("tx_id")
    @classmethod
    def _tx(cls, v: str | None) -> str | None:
        return None if v is None else validate_tx_id(v)

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.tx_id is None) == (self.transaction is None):
            raise ValueError("send exactly one of tx_id or transaction")
        return self


class PrepaidRefundReject(StrictModel):
    reason: str = Field(min_length=1, max_length=PREPAID_REFUND_REASON_MAX_LENGTH)


PrepaidLedgerKindName = Literal["refund", "expiry", "failed_delivery_credit"]
FailedDeliveryCreditReason = Literal["attempts_exhausted", "window_expired"]
DeliveryFailureName = Literal["upstream_5xx", "connect_error", "timeout", "oversized"]


class PrepaidLedgerEntryRead(ReadModel):
    id: uuid.UUID
    payer_address: str
    kind: PrepaidLedgerKindName
    direction: Literal["credit", "debit"]
    amount_sompi: BalanceSompiStr
    """Positive, except a failed-delivery credit fully clamped by the balance cap (0, see shortfall_sompi)."""
    balance_after_sompi: BalanceSompiStr
    tx_id: str | None
    refund_id: uuid.UUID | None
    note: str | None
    created_at: datetime
    # failed_delivery_credit rows only
    settlement_id: uuid.UUID | None = None
    slug: str | None = None
    credit_reason: FailedDeliveryCreditReason | None = None
    shortfall_sompi: BalanceSompiStr = "0"

    @field_validator("amount_sompi", "balance_after_sompi", "shortfall_sompi", mode="before")
    @classmethod
    def _sompi(cls, v: object) -> object:
        return str(v) if isinstance(v, int) else v


# ---------------------------------------------------------------- failed-delivery auto-credit


class FailedDeliveryCreditReceipt(X402Header):
    """Body of the X-KasGate-Credit response header: the paid call failed for good and its merchant share is now
    prepaid credit at this merchant (spend it with X-KasGate-Prepaid debits). The on-chain payment is not reversed."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    creditId: uuid.UUID
    """The `prepaid_ledger_entries.id`. Same value as `credit_id` on each item of POST /v1/prepaid/credits/status."""
    kind: Literal["failed_delivery_credit"]
    txId: Annotated[str, Field(pattern=TX_ID_RE.pattern)]
    merchantId: uuid.UUID
    creditSompi: SompiStr
    balanceSompi: BalanceSompiStr
    reason: FailedDeliveryCreditReason
    shortfallSompi: BalanceSompiStr | None = None
    """Part of the merchant share not credited because the balance reached PREPAID_MAX_BALANCE_SOMPI."""


class PrepaidCreditStatusChallengeRequest(StrictModel):
    """POST /v1/prepaid/credits/challenge: the text to sign to read this key's failed-delivery credit."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    slug: Annotated[str, Field(pattern=SLUG_RE)]
    payer_address: str

    @field_validator("payer_address")
    @classmethod
    def _payer(cls, v: str) -> str:
        return validate_kaspa_address(v)


class PrepaidCreditStatusChallenge(BaseModel):
    """Sign `message` with the depositing key and POST {nonce, signature, before?, limit?} to /credits/status.

    The challenge is single use: each page of credits/status needs a fresh challenge.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    nonce: Annotated[str, Field(pattern=NONCE_RE)]
    message: str
    action: Literal["credits"]
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    amount_sompi: Literal["0"]
    """Always "0": a credits challenge never holds or refunds sompi. The signed message carries Amount: 0."""
    refund_id: None
    expires_at: datetime


class PrepaidCreditStatusRequest(PrepaidRefundSigned):
    """POST /v1/prepaid/credits/status: a signed `credits` challenge, plus an optional page.

    `limit` defaults to 10 and is at most 100. `before` is the opaque `next_cursor` from a previous page.
    Each request consumes the challenge; ask for a new one to read the next page.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    before: str | None = None
    """Opaque cursor (`next_cursor` from the previous page). Omit it to read the newest page."""
    limit: Annotated[int, Field(ge=1, le=MAX_CREDIT_STATUS_LIMIT)] = DEFAULT_CREDIT_STATUS_LIMIT

    @field_validator("before")
    @classmethod
    def _before(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return v


class BuyerCreditStatusItem(StrictModel):
    """One failed-delivery credit in the signed POST /v1/prepaid/credits/status reply (newest first)."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    credit_id: uuid.UUID
    """The `prepaid_ledger_entries.id`. Same value as `creditId` on the X-KasGate-Credit receipt."""
    tx_id: Annotated[str, Field(pattern=TX_ID_RE.pattern)]
    slug: Annotated[str, Field(pattern=SLUG_RE)]
    credit_sompi: BalanceSompiStr
    shortfall_sompi: BalanceSompiStr
    reason: FailedDeliveryCreditReason
    created_at: datetime


class BuyerCreditStatus(StrictModel):
    """JSON body of signed POST /v1/prepaid/credits/status (CONTRACT v2.14).

    Failed-delivery credit is call-only: `refundable_sompi` (deposited and unspent, minus an open refund or
    cancel-cooldown hold) is what a refund may take; `credit_balance_sompi` can only pay for calls.
    `credits` is one page (newest first). `next_cursor` is null when there are no further pages.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    merchant_id: uuid.UUID
    credited_sompi: BalanceSompiStr
    """All failed-delivery credit ever added to this balance (the `credited_sompi` total)."""
    credit_balance_sompi: BalanceSompiStr
    """Unspent call-only credit (spent before deposited sompi; never refundable)."""
    refundable_sompi: BalanceSompiStr
    credit_count: Annotated[int, Field(ge=0)]
    """Total credits at this merchant for this key, not the size of this page."""
    credits: Annotated[list[BuyerCreditStatusItem], Field(max_length=MAX_CREDIT_STATUS_LIMIT)]
    next_cursor: str | None
    """Opaque cursor for the next older page; null when this is the last. Bind it as `before` on a new challenge."""


class PrepaidCreditRead(BaseModel):
    """GET /v1/prepaid/credits: one `failed_delivery_credit` ledger entry joined with the paid call it credits."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: uuid.UUID
    kind: Literal["failed_delivery_credit"]
    tx_id: Annotated[str, Field(pattern=TX_ID_RE.pattern)]
    settlement_id: uuid.UUID
    endpoint_id: uuid.UUID
    slug: Annotated[str, Field(pattern=SLUG_RE)]
    payer_address: str
    payment_scheme: PaymentScheme
    amount_sompi: SompiStr
    """What the buyer paid on-chain for the call."""
    fee_sompi: BalanceSompiStr
    """Platform fee in output 1: already paid to the treasury and NOT reversed."""
    credit_sompi: BalanceSompiStr
    """The merchant share credited to the buyer's prepaid balance at this merchant (call-only, non-refundable)."""
    shortfall_sompi: BalanceSompiStr
    """The part of the merchant share not credited because the balance reached PREPAID_MAX_BALANCE_SOMPI."""
    balance_after_sompi: BalanceSompiStr
    reason: FailedDeliveryCreditReason
    delivery_failure: DeliveryFailureName
    upstream_status_code: Annotated[int, Field(ge=500)] | None
    delivery_attempts: Annotated[int, Field(ge=1)]
    settled_at: datetime | None
    created_at: datetime


class FailedDeliveryPolicyRead(BaseModel):
    """GET/PUT /v1/prepaid/failed-delivery-policy. The policy in force when a call SETTLES is stamped on it: while
    `enabled`, its last delivery failing for good (5xx, connection error, and a timeout if `credit_timeouts`) is
    credited to the buyer's prepaid balance. A later change never adds or drops credit for calls already paid.
    `enabled_at` / `disabled_at` are the times of the last switch on / off."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    enabled: bool
    credit_timeouts: bool
    enabled_at: datetime
    disabled_at: datetime | None


class FailedDeliveryPolicyUpdate(StrictModel):
    """Omitted fields keep their current value; at least one must be given."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    enabled: bool | None = None
    credit_timeouts: bool | None = None

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.enabled is None and self.credit_timeouts is None:
            raise ValueError("give enabled and/or credit_timeouts")
        return self


# ---------------------------------------------------------------- free trial calls (CONTRACT v2.12)


class TrialOffer(X402Header):
    """Body of the X-KasGate-Trial-Offer header on a 402 from an endpoint with free trial calls."""

    scheme: Literal["kasgate-trial-v1"] = "kasgate-trial-v1"
    freeTrialCalls: Annotated[int, Field(ge=1, le=TRIAL_MAX_CALLS)]
    challengeUrl: str
    statusUrl: str


X402ErrorBody.model_rebuild()


class TrialChallengeRequest(PrepaidChallengeRequest):
    """Ask for the challenge of ONE free trial call: same fields and rules as a prepaid debit challenge. `path` is
    the exact proxy path to be called incl. the query string; `body_hash` is prepaid_body_hash(body)."""


class TrialChallenge(BaseModel):
    nonce: str
    message: str
    """Sign exactly this text with the key of payer_address (kaspa sign_message) and send
    X-KasGate-Trial: Base64(JSON{nonce, signature}) on the call."""
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    method: str
    path: str
    body_hash: str
    free_trial_calls: int
    calls_used: int
    remaining: int
    expires_at: datetime


class TrialCallHeader(PrepaidDebitHeader):
    """Body of the X-KasGate-Trial header: the nonce of a trial challenge and the buyer's signature over it."""


class TrialReceipt(X402Header):
    """Body of the X-KasGate-Trial-Receipt response header."""

    trialCallId: uuid.UUID
    nonce: str
    limit: int
    remaining: int
    status: Literal["used", "refunded"]


class TrialStatusRead(BaseModel):
    slug: str
    merchant_id: uuid.UUID
    payer_address: str
    free_trial_calls: int
    calls_used: int
    remaining: int
    """Trial calls this key can still use here (0 while the endpoint's daily trial cap is reached)."""


class TrialCallRead(ReadModel):
    id: uuid.UUID
    endpoint_id: uuid.UUID
    payer_address: str
    nonce: str
    status: Literal["used", "refunded"]
    request_method: str
    request_path: str
    upstream_status_code: int | None
    created_at: datetime
    refunded_at: datetime | None


# ---------------------------------------------------------------- merchant webhooks (CONTRACT v2.12)

WEBHOOK_URL_MAX_LENGTH = 2048
WEBHOOK_API_VERSION = "2.12"
WEBHOOK_SIGNATURE_HEADER = "X-KasGate-Signature"
WEBHOOK_TIMESTAMP_HEADER = "X-KasGate-Timestamp"
WEBHOOK_EVENT_ID_HEADER = "X-KasGate-Event-Id"
WEBHOOK_EVENT_TYPE_HEADER = "X-KasGate-Event-Type"
WEBHOOK_DELIVERY_ID_HEADER = "X-KasGate-Delivery-Id"
# Wave 4A cross-network replay hardening: the envelope's top-level `network`, echoed on every delivery.
WEBHOOK_NETWORK_HEADER = "X-KasGate-Network"
WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS = 300
WebhookEventType = Literal[
    "payment.settled",
    "prepaid.deposit",
    "prepaid.debit",
    "trial.used",
    "endpoint.created",
    "endpoint.updated",
    "prepaid.refund.requested",
    "prepaid.refund.paid",
    "prepaid.refund.rejected",
    "prepaid.refund.cancelled",
    "prepaid.refund.payout_reverted",
    "prepaid.credit.expired",
    "prepaid.credit.failed_delivery",
    "prepaid.credit.failed_delivery_shortfall",
    "channel.opened",
    "channel.closed",
    "channel.refunded",
    "pay.kas_confirmed",
    "pay.stablecoin_settled",
    "pay.reconciled",
    "pay.refund_created",
    "pay.refund_completed",
    "payment.detected",
    "payment.confirmed",
    "settlement.completed",
    "payment.expired",
]
WebhookDeliveryStatus = Literal["pending", "delivering", "succeeded", "dead"]
_LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".localdomain")


NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
IPV4_COMPATIBLE = ipaddress.ip_network("::/96")  # deprecated by RFC 4291; still routed to the v4 host by some stacks
SITE_LOCAL = ipaddress.ip_network("fec0::/10")  # deprecated by RFC 3879; Python counts it as global
# RFC 2765 SIIT IPv4-translated (not the v4-mapped ::ffff:0.0.0.0/96). Written unshortened so Python cannot
# parse it as a mapped address.
SIIT_IPV4_TRANSLATED = ipaddress.ip_network("0:0:0:0:ffff:0:0:0/96")


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses a v6 address can tunnel to: v4-mapped, 6to4, Teredo (server and client) and NAT64."""
    found: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        found.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        found.append(ip.sixtofour)
    if ip.teredo is not None:
        found.extend(ip.teredo)
    if ip in NAT64_WELL_KNOWN:
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return found


def is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True unless `ip` is a public unicast address (and, for IPv6, so is every IPv4 address it tunnels to).

    The whole IPv4-compatible ``::/96`` block, site-local ``fec0::/10`` and SIIT IPv4-translated
    ``0:0:0:0:ffff:0:0:0/96`` (``::ffff:0:0:0/96``) are refused outright: none is a real public destination, and
    they slip past ``is_global``.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in IPV4_COMPATIBLE or ip in SITE_LOCAL or ip in SIIT_IPV4_TRANSLATED:
            return True
        if any(is_forbidden_ip(inner) for inner in _embedded_ipv4(ip)):
            return True
    return not ip.is_global or ip.is_multicast


def validate_webhook_url(value: str) -> str:
    """HTTPS only, no credentials or fragment, and not a local name or a non-public IP literal.

    Names are resolved again at delivery time by the SSRF guard (every resolved address must be public).
    """
    if len(value) > WEBHOOK_URL_MAX_LENGTH:
        raise ValueError(f"url must be at most {WEBHOOK_URL_MAX_LENGTH} characters")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in value):
        raise ValueError("url must be printable ASCII without spaces")
    try:
        parsed = HttpUrl(value)
    except ValidationError as exc:
        raise ValueError("url is not a valid URL") from exc
    if parsed.scheme != "https":
        raise ValueError("webhook url must use https://")
    if parsed.username or parsed.password:
        raise ValueError("webhook url must not contain credentials")
    if parsed.fragment:
        raise ValueError("webhook url must not contain a fragment")
    host = (parsed.host or "").strip("[]").lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(_LOCAL_HOST_SUFFIXES):
        raise ValueError("webhook url may not target a local host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("webhook url host must be a public domain name") from None
        return str(parsed)
    if is_forbidden_ip(ip):
        raise ValueError("webhook url may not target a private, loopback, link-local or reserved IP")
    return str(parsed)


def _event_types(value: list[str]) -> list[str]:
    return sorted(set(value))


class WebhookCreate(StrictModel):
    url: str = Field(min_length=12, max_length=WEBHOOK_URL_MAX_LENGTH)
    event_types: list[WebhookEventType] = Field(min_length=1, max_length=len(WEBHOOK_EVENT_TYPES))
    description: str | None = Field(default=None, max_length=200)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return validate_webhook_url(v)

    @field_validator("event_types")
    @classmethod
    def _types(cls, v: list[str]) -> list[str]:
        return _event_types(v)


class WebhookUpdate(StrictModel):
    url: str | None = Field(default=None, min_length=12, max_length=WEBHOOK_URL_MAX_LENGTH)
    event_types: list[WebhookEventType] | None = Field(default=None, min_length=1, max_length=len(WEBHOOK_EVENT_TYPES))
    description: str | None = Field(default=None, max_length=200)
    is_active: bool | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        return None if v is None else validate_webhook_url(v)

    @field_validator("event_types")
    @classmethod
    def _types(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _event_types(v)


class WebhookRead(ReadModel):
    id: uuid.UUID
    url: str
    description: str | None
    event_types: list[str]
    secret_prefix: str
    """The first characters of the signing secret, so a merchant can tell secrets apart. Never the secret."""
    is_active: bool
    created_at: datetime
    updated_at: datetime


class WebhookCreated(BaseModel):
    webhook: WebhookRead
    secret: str = Field(description="HMAC-SHA256 signing secret (whsec_...). Shown once; store it now.")
    previous_secret_expires_at: datetime | None = Field(
        default=None,
        description="rotate-secret only: until then every delivery also carries a v1= signature made with the "
        "secret this rotation replaced (null on create, or when the overlap is configured to 0).",
    )


class WebhookDeliveryRead(BaseModel):
    id: uuid.UUID
    webhook_id: uuid.UUID
    event_id: str
    event_type: str
    status: WebhookDeliveryStatus
    attempts: int
    next_attempt_at: datetime | None
    last_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None
    created_at: datetime


class WebhookEventTypes(BaseModel):
    event_types: list[str]
    api_version: str = WEBHOOK_API_VERSION
    signature_header: str = WEBHOOK_SIGNATURE_HEADER
    timestamp_header: str = WEBHOOK_TIMESTAMP_HEADER
    timestamp_tolerance_seconds: int = WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS


# ---------------------------------------------------------------- Wave 4B stablecoin swap settlement (KasGate Pay)

StablecoinRailName = Literal["base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "tron:usdt"]
# Request rail names are free text so case / whitespace variants and retired aliases (usdt:trc20) reach the rail check
# and get the same 422 unsupported_rail as the exact retired name, instead of a schema literal_error.
StablecoinRailInput = Annotated[str, Field(min_length=1, max_length=32)]
STABLECOIN_USD_PATTERN: Final = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"


class StablecoinQuoteRequest(StrictModel):
    """POST /v1/pay/stablecoin/quote: what the buyer would pay for the merchant to receive exactly the amount."""

    settlement_rail: StablecoinRailInput
    merchant_payout_usd: str = Field(pattern=STABLECOIN_USD_PATTERN, max_length=16)


class StablecoinSettlementCreate(StrictModel):
    """POST /v1/pay/stablecoin/settlements: settle a pending Pay order in USDC (Base) or USDT (TRC20)."""

    session_id: str = Field(pattern=r"^pay_[0-9a-f]{32}$")
    settlement_rail: StablecoinRailInput
    merchant_payout_address: str = Field(min_length=1, max_length=128)
    buyer_refund_address: str = Field(min_length=1, max_length=128)


class StablecoinPaymentSubmit(StrictModel):
    """POST /v1/pay/stablecoin/settlements/{id}/payment: the buyer's atomic 2-output Kaspa transaction id."""

    buyer_kas_txid: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class StablecoinTxOutput(BaseModel):
    role: Literal["swap_deposit", "protocol_fee"]
    address: str
    amount_sompi: int


class FeeLineItem(BaseModel):
    """One itemized line of a stablecoin quote / settlement.

    The swap spread (provider rate vs the oracle, inside the `max_bps` buffer) is its own line, separate from the
    KasGate fee; the Kaspa network fee is passed through at cost.
    """

    kind: Literal["swap_input", "swap_spread", "kasgate_fee", "network_fee"]
    label: str
    amount_sompi: int | None
    bps: int | None = None
    max_bps: int | None = None
    included_in: Literal["swap_input"] | None = None
    pass_through: bool = False


def stablecoin_fee_lines(
    *,
    swap_input_sompi: int,
    protocol_fee_sompi: int,
    spread_bps: int,
    max_spread_bps: int,
    platform_fee_bps: int | None,
) -> list[FeeLineItem]:
    """Itemized lines: swap input, swap spread (included in the swap input), KasGate fee, network fee (at cost)."""
    spread_sompi = swap_input_sompi * max(spread_bps, 0) // BPS_DENOMINATOR
    return [
        FeeLineItem(kind="swap_input", label="Swap input (paid to the swap provider)", amount_sompi=swap_input_sompi),
        FeeLineItem(
            kind="swap_spread",
            label="Swap spread (provider rate vs market, within the buffer)",
            amount_sompi=spread_sompi,
            bps=spread_bps,
            max_bps=max_spread_bps,
            included_in="swap_input",
        ),
        FeeLineItem(kind="kasgate_fee", label="KasGate fee", amount_sompi=protocol_fee_sompi, bps=platform_fee_bps),
        FeeLineItem(
            kind="network_fee", label="Kaspa network fee (passed through at cost)", amount_sompi=None, pass_through=True
        ),
    ]


class StablecoinQuoteOut(BaseModel):
    provider: str
    rail: StablecoinRailName
    fee_bearer: Literal["buyer"] = "buyer"
    merchant_payout_usd: str
    swap_input_sompi: int
    protocol_fee_sompi: int
    total_buyer_sompi: int
    implied_kas_usd: str
    oracle_kas_usd: str
    oracle_sources_used: int
    oracle_dispersion_bps: int
    spread_bps: int
    partner_commission_bps: int
    min_amount_kas: str
    max_amount_kas: str
    treasury_address: str
    valid_until: datetime
    line_items: list[FeeLineItem] = Field(default_factory=list)


class StablecoinSettlementOut(BaseModel):
    """A stablecoin settlement with its atomic 2-output split and the 3-hash reconciliation fields."""

    id: uuid.UUID
    pay_order_id: uuid.UUID
    session_id: str
    network: str
    rail: StablecoinRailName
    provider: str
    status: str
    provider_status: str | None
    fee_bearer: Literal["buyer"] = "buyer"
    merchant_payout_usd: str
    merchant_payout_address: str
    buyer_refund_address: str
    swap_deposit_address: str
    treasury_address: str
    swap_input_sompi: int
    protocol_fee_sompi: int
    total_buyer_sompi: int
    outputs: list[StablecoinTxOutput]
    oracle_kas_usd: str
    oracle_sources_used: int
    oracle_dispersion_bps: int
    spread_bps: int
    rate_id: str
    quote_expires_at: datetime
    buyer_kas_txid: str | None
    swap_order_id: str
    swap_tx_hash: str | None
    merchant_stablecoin_tx_hash: str | None
    receipt: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    settled_at: datetime | None
    line_items: list[FeeLineItem] = Field(default_factory=list)


class StablecoinConfigOut(BaseModel):
    enabled: bool
    network: str
    provider_mode: Literal["mock", "live"]
    rails: list[StablecoinRailName]
    fee_bearer: Literal["buyer"] = "buyer"
    platform_fee_bps: int
    platform_fee_min_sompi: int
    partner_commission_bps: int = 0
    max_spread_bps: int
    pay_direct_l1_min_sompi: int = 2_667_000_000
    beta_max_checkout_usd: str
    beta_daily_merchant_cap_usd: str
    beta_daily_global_cap_usd: str


class PublicLatestSettlement(BaseModel):
    """Latest verified on-chain settlement for public explorer links (no payer/private fields)."""

    network: str
    tx_id: str | None = None
    settled_at: datetime | None = None
    merchant_address: str | None = None
