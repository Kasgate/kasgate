"""KasGate Pay checkout API (KCOS-19): hosted USD checkout sessions settled on Kaspa testnet-10.

Endpoints (all testnet-10 only; any other network answers 403 "pay_testnet_only"):

* GET  /v1/pay/config                        - network, script URL, KAS/USD rate and the supported rails.
* POST /v1/pay/sessions                      - quote an immutable server-side session (201, 15 minute expiry).
* GET  /v1/pay/sessions/{session_id}         - session state, plus the payout and receipt once settled.
* POST /v1/pay/sessions/{session_id}/confirm - settle with an L1 txid, or a TN10 demo simulation (200).

Security invariants of /confirm:

1. The body is {txid} or {sandbox_simulate: true} only (extra="forbid"); amount, quote and settlement fields can only
   come from the stored session.
2. "SET kasgate:pay:session:lock:<id> NX EX" serialises confirms of one session, so it settles and pays out once.
3. Kyle's rule: the txid is locked BEFORE it is verified ("SET kasgate:pay:txid:<txid> NX" and the replay lock shared
   with the proxy, "kasgate:tx:<txid>"). The locks are deleted ONLY when on-chain verification fails; once it passes
   they are made permanent, so one txid can never settle two sessions (or a session and a /p/{slug} call).
4. sandbox_simulate is accepted only on kaspa:testnet-10 for a session created with demo=true.
5. Settlement issues a BIP-340 signed kasgate-receipt-v1 stored under kasgate:receipt:<txid> (GET /v1/receipts/{id}).

Settlement-address validation and L1 verification come from app.pay_addresses (owned by 02). Until that module is on
main, a local testnet-10 shim with the same call signatures is used (PAY_ADDRESSES_SOURCE says which one is live).
"""

import hashlib
import importlib
import inspect
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Annotated, Any, Final, Literal, Protocol
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.channels.chain import utxo_view
from app.config import SOMPI_PER_KAS, get_settings
from app.deps import RateProvider, get_oracle, get_redis
from app.oracle import OracleUnavailableError
from app.pay_router import (
    DIRECT_KAS_RAILS,
    PAY_NETWORK,
    STABLECOIN_RAILS,
    SUPPORTED_RAILS,
    PayoutError,
    PayoutNetworkError,
    PayoutRecord,
    PayoutRouter,
    SettlementEvidence,
    default_routers,
    rail_label,
    select_router,
)
from app.payments import PaymentVerificationError
from app.proxy import REPLAY_LOCK_TTL_SECONDS
from app.proxy import lock_key as shared_tx_lock_key
from app.receipts import receipt_redis_key, sign_receipt, store_receipt
from app.security import RateLimit, limit_by_ip
from app.x402_v2 import canonical_json

logger = logging.getLogger("kasgate.pay")

SCRIPT_URL: Final = "https://kasgate.dagvault.io/pay/v1/auto.js"
SESSION_TTL_SECONDS: Final = 900
# Expired sessions stay readable for an hour so /confirm can answer 410 rather than 404.
EXPIRED_RETENTION_SECONDS: Final = 3600
SETTLED_RETENTION_SECONDS: Final = 86_400
SESSION_LOCK_TTL_SECONDS: Final = 120
MAX_BODY_BYTES: Final = 16 * 1024
FALLBACK_KAS_USD_RATE: Final = Decimal("0.10000000")
AMOUNT_MIN_USD: Final = Decimal("0.01")
AMOUNT_MAX_USD: Final = Decimal("10000.00")
DEMO_AMOUNT_MIN_USD: Final = Decimal("0.50")
DEMO_AMOUNT_MAX_USD: Final = Decimal("250.00")
SANDBOX_REF_TAG: Final = "kasgate-pay-sandbox-v1"

SESSION_KEY_PREFIX: Final = "kasgate:pay:session:"
SESSION_LOCK_PREFIX: Final = "kasgate:pay:session:lock:"
TXID_LOCK_PREFIX: Final = "kasgate:pay:txid:"

_SESSION_ID_RE: Final = re.compile(r"^pay_[0-9a-f]{32}$")
_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")

RATE_LIMIT_PAY: Final = RateLimit("pay_checkout", "rl_unpaid_proxy_per_minute", 60)

router = APIRouter(prefix="/v1/pay", tags=["pay"])


def session_key(session_id: str) -> str:
    return f"{SESSION_KEY_PREFIX}{session_id}"


def session_lock_key(session_id: str) -> str:
    return f"{SESSION_LOCK_PREFIX}{session_id}"


def txid_lock_key(txid: str) -> str:
    return f"{TXID_LOCK_PREFIX}{txid}"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------- app.pay_addresses (02) bridge


class ValidateSettlementAddress(Protocol):
    def __call__(self, asset: str, chain: str, address: str, *, network: str = PAY_NETWORK) -> object: ...


class VerifyPayL1Settlement(Protocol):
    def __call__(
        self,
        txid: str,
        *,
        expected_address: str,
        min_amount_sompi: int,
        kaspa_engine: Any,
        expected_network: str = PAY_NETWORK,
    ) -> object: ...


class ShimSettlementAddressError(Exception):
    """Shim stand-in for app.pay_addresses.SettlementAddressError: stable code plus a message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ShimValidatedSettlementTarget:
    asset: str
    chain: str
    address: str
    network: str


@dataclass(frozen=True)
class ShimL1SettlementVerification:
    txid: str
    address: str
    amount_sompi: int
    network: str


_B58_ALPHABET: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EVM_CHAINS: Final = frozenset({"base", "bnb"})


def _b58decode(text: str) -> bytes | None:
    number = 0
    for char in text:
        digit = _B58_ALPHABET.find(char)
        if digit < 0:
            return None
        number = number * 58 + digit
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + body


def _shim_kaspa_address_ok(address: str) -> bool:
    from kaspa import Address

    return bool(Address.validate(address))


def shim_validate_settlement_address(
    asset: str, chain: str, address: str, *, network: str = PAY_NETWORK
) -> ShimValidatedSettlementTarget:
    """Testnet-10 settlement address checks (Kaspa, EVM, Solana, Tron) with app.pay_addresses' signature."""
    if network != PAY_NETWORK:
        raise ShimSettlementAddressError("pay_testnet_only", "KasGate Pay is testnet-10 only")
    rail = (asset, chain)
    if rail not in DIRECT_KAS_RAILS and rail not in STABLECOIN_RAILS:
        raise ShimSettlementAddressError("unsupported_rail", f"{asset}:{chain} is not a supported settlement rail")
    if address != address.strip() or not address or len(address) > 128:
        raise ShimSettlementAddressError("invalid_settlement_address", "settlement_address is malformed")
    if chain == "kaspa":
        if address.startswith("kaspa:"):
            raise ShimSettlementAddressError("mainnet_address_refused", "mainnet Kaspa addresses are refused")
        if not address.startswith("kaspatest:") or not _shim_kaspa_address_ok(address):
            raise ShimSettlementAddressError(
                "invalid_settlement_address", "settlement_address is not a valid kaspatest: address"
            )
    elif chain in _EVM_CHAINS:
        if not _EVM_RE.fullmatch(address) or int(address[2:], 16) == 0:
            raise ShimSettlementAddressError("invalid_settlement_address", "settlement_address is not an EVM address")
    elif chain == "solana":
        decoded = _b58decode(address) if 32 <= len(address) <= 44 else None
        if decoded is None or len(decoded) != 32:
            raise ShimSettlementAddressError("invalid_settlement_address", "settlement_address is not a Solana address")
    elif chain == "trc20":
        decoded = _b58decode(address) if len(address) == 34 and address.startswith("T") else None
        if (
            decoded is None
            or len(decoded) != 25
            or decoded[0] != 0x41
            or hashlib.sha256(hashlib.sha256(decoded[:21]).digest()).digest()[:4] != decoded[21:]
        ):
            raise ShimSettlementAddressError("invalid_settlement_address", "settlement_address is not a Tron address")
    else:
        raise ShimSettlementAddressError("unsupported_rail", f"{asset}:{chain} is not a supported settlement rail")
    return ShimValidatedSettlementTarget(asset=asset, chain=chain, address=address, network=network)


async def shim_verify_pay_l1_settlement(
    txid: str,
    *,
    expected_address: str,
    min_amount_sompi: int,
    kaspa_engine: Any,
    expected_network: str = PAY_NETWORK,
) -> ShimL1SettlementVerification:
    """Accepted-on-L1 check via the node UTXO index: the outputs of "txid" paying "expected_address" must sum to
    at least "min_amount_sompi". Unknown, unaccepted (mempool) and wrong-address txids are not found."""
    if expected_network != PAY_NETWORK:
        raise ShimSettlementAddressError("pay_testnet_only", "KasGate Pay is testnet-10 only")
    lookup = getattr(kaspa_engine, "utxos_for_address", None)
    if lookup is None:
        raise ShimSettlementAddressError("l1_unavailable", "the Kaspa engine cannot look up UTXOs")
    entries = await lookup(expected_address)
    total = 0
    found = False
    for entry in entries if isinstance(entries, list) else []:
        try:
            view = utxo_view(entry)
        except ValueError:
            continue
        if view.tx_id == txid:
            found = True
            total += view.amount_sompi
    if not found:
        raise ShimSettlementAddressError(
            "l1_payment_not_found",
            "no accepted output of this txid pays the deposit address (unknown, unconfirmed or wrong address)",
        )
    if total < min_amount_sompi:
        raise ShimSettlementAddressError("l1_underpaid", f"paid {total} sompi; the session requires {min_amount_sompi}")
    return ShimL1SettlementVerification(txid=txid, address=expected_address, amount_sompi=total, network=PAY_NETWORK)


@dataclass(frozen=True)
class PayAddressesApi:
    source: Literal["app.pay_addresses", "shim"]
    validate_settlement_address: ValidateSettlementAddress
    verify_pay_l1_settlement: VerifyPayL1Settlement
    settlement_address_error: type[Exception]


def load_pay_addresses() -> PayAddressesApi:
    """02's app.pay_addresses when it is importable, else the local testnet-10 shim with the same signatures."""
    try:
        module = importlib.import_module("app.pay_addresses")
    except ModuleNotFoundError as exc:
        if exc.name != "app.pay_addresses":
            raise
        return PayAddressesApi(
            source="shim",
            validate_settlement_address=shim_validate_settlement_address,
            verify_pay_l1_settlement=shim_verify_pay_l1_settlement,
            settlement_address_error=ShimSettlementAddressError,
        )
    return PayAddressesApi(
        source="app.pay_addresses",
        validate_settlement_address=module.validate_settlement_address,
        verify_pay_l1_settlement=module.verify_pay_l1_settlement,
        settlement_address_error=module.SettlementAddressError,
    )


PAY_ADDRESSES: Final = load_pay_addresses()
PAY_ADDRESSES_SOURCE: Final = PAY_ADDRESSES.source
validate_settlement_address: Final = PAY_ADDRESSES.validate_settlement_address
verify_pay_l1_settlement: Final = PAY_ADDRESSES.verify_pay_l1_settlement
SettlementAddressError: Final = PAY_ADDRESSES.settlement_address_error


# ---------------------------------------------------------------- dependencies (overridable in tests)


def get_pay_network() -> str:
    return get_settings().kaspa_network


def get_settlement_validator() -> ValidateSettlementAddress:
    return PAY_ADDRESSES.validate_settlement_address


def get_l1_verifier() -> VerifyPayL1Settlement:
    return PAY_ADDRESSES.verify_pay_l1_settlement


def get_payout_routers() -> tuple[PayoutRouter, ...]:
    return default_routers()


def get_pay_engine(request: Request) -> Any:
    return getattr(request.app.state, "engine", None)


# ---------------------------------------------------------------- models


class PayApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(status_code=self.status_code, content={"error": self.code, "message": self.message})


def _not_found() -> PayApiError:
    return PayApiError(404, "session_not_found", "no such checkout session")


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    merchant_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    item_name: str | None = Field(default=None, min_length=1, max_length=200)
    sku: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
    amount_usd: str = Field(min_length=1, max_length=16)
    settlement_asset: str = Field(pattern=r"^[A-Za-z]{2,10}$")
    settlement_chain: str = Field(pattern=r"^[A-Za-z0-9]{2,16}$")
    settlement_address: str = Field(min_length=1, max_length=128)
    origin_url: str | None = Field(default=None, min_length=1, max_length=2048)
    demo: bool = False

    @field_validator("item_name")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        if value is not None and _CONTROL_RE.search(value):
            raise ValueError("must not contain control characters")
        return value

    @field_validator("origin_url")
    @classmethod
    def _origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _CONTROL_RE.search(value) or any(ch.isspace() for ch in value):
            raise ValueError("must not contain whitespace or control characters")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an absolute http(s) URL")
        return value


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    txid: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    sandbox_simulate: bool = False


class PaySession(BaseModel):
    """The immutable server-side quote, plus the settlement result once settled. Stored as JSON in Redis."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    session_id: str = Field(pattern=r"^pay_[0-9a-f]{32}$")
    status: Literal["pending", "settled"]
    network: Literal["kaspa:testnet-10"]
    merchant_id: str
    item_name: str | None
    sku: str | None
    origin_url: str | None
    amount_usd: str
    quoted_sompi: int = Field(ge=1)
    kas_usd_rate: str
    kas_usd_rate_source: Literal["oracle", "fallback"]
    settlement_asset: str
    settlement_chain: str
    settlement_address: str
    rail: str
    deposit_address: str
    demo: bool
    created_at: str
    expires_at: str
    settled_at: str | None = None
    settlement_kind: Literal["l1", "sandbox_simulated"] | None = None
    txid: str | None = None
    payout: PayoutRecord | None = None
    receipt: dict[str, Any] | None = None


def _summarize(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False, include_context=False)[:5]:
        loc = ".".join(str(part) for part in error["loc"])[:64] or "body"
        parts.append(f"{loc}: {error['msg']}")
    return "; ".join(parts)


async def _parse_body[M: BaseModel](request: Request, model: type[M]) -> M:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise PayApiError(413, "body_too_large", f"request body must be at most {MAX_BODY_BYTES} bytes")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise PayApiError(413, "body_too_large", f"request body must be at most {MAX_BODY_BYTES} bytes")
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        raise PayApiError(422, "invalid_json", "request body must be a JSON object") from None
    if not isinstance(payload, dict):
        raise PayApiError(422, "invalid_json", "request body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise PayApiError(422, "invalid_request", _summarize(exc)) from None


def parse_amount_usd(raw: str, *, demo: bool) -> Decimal:
    """A strict "12.34" decimal string (at most 2 places, no sign/exponent/whitespace) within the allowed range."""
    if not _AMOUNT_RE.fullmatch(raw):
        raise PayApiError(
            422, "invalid_amount_usd", "amount_usd must be a decimal string with at most 2 decimal places"
        )
    amount = Decimal(raw).quantize(Decimal("0.01"))
    low, high = (DEMO_AMOUNT_MIN_USD, DEMO_AMOUNT_MAX_USD) if demo else (AMOUNT_MIN_USD, AMOUNT_MAX_USD)
    if not low <= amount <= high:
        kind = "demo " if demo else ""
        raise PayApiError(422, "amount_out_of_range", f"{kind}amount_usd must be between {low} and {high}")
    return amount


def quote_sompi(amount_usd: Decimal, rate: Decimal) -> int:
    """Sompi owed for "amount_usd" at "rate" USD per KAS, rounded UP so the merchant is never short-changed."""
    return int((amount_usd * SOMPI_PER_KAS / rate).to_integral_value(rounding=ROUND_CEILING))


async def _rate(oracle: RateProvider, *, allow_fallback: bool) -> tuple[Decimal, Literal["oracle", "fallback"]]:
    try:
        rate = await oracle.get_rate()
    except (OracleUnavailableError, RedisError) as exc:
        logger.warning("KAS/USD oracle unavailable for KasGate Pay: %s", exc)
    else:
        try:
            usable = isinstance(rate, Decimal) and rate.is_finite() and rate > 0
        except InvalidOperation:
            usable = False
        if usable:
            return rate, "oracle"
    if allow_fallback:
        return FALLBACK_KAS_USD_RATE, "fallback"
    raise PayApiError(503, "oracle_unavailable", "no fresh KAS/USD rate is available; try again shortly")


def _require_testnet(network: str) -> None:
    if network != PAY_NETWORK:
        raise PayApiError(403, "pay_testnet_only", "KasGate Pay is available on kaspa:testnet-10 only")


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value if isinstance(value, str) else None


def _target_str(target: object, name: str, default: str) -> str:
    value = getattr(target, name, None)
    return value if isinstance(value, str) and value else default


async def _load_session(redis: Redis, session_id: str) -> PaySession:
    try:
        raw = _text(await redis.get(session_key(session_id)))
    except RedisError:
        raise PayApiError(503, "service_unavailable", "session store unavailable") from None
    if raw is None:
        raise _not_found()
    try:
        return PaySession.model_validate_json(raw)
    except ValidationError:
        logger.error("stored KasGate Pay session %s is malformed", session_id)
        raise _not_found() from None


def _public(session: PaySession) -> dict[str, Any]:
    return session.model_dump(mode="json")


def _check_confirmable(session: PaySession, now: datetime) -> None:
    if session.status == "settled":
        raise PayApiError(409, "session_already_settled", "this checkout session is already settled")
    if now >= datetime.fromisoformat(session.expires_at):
        raise PayApiError(410, "session_expired", "this checkout session has expired; create a new one")


# ---------------------------------------------------------------- endpoints


@router.get("/config")
async def pay_config(
    network: Annotated[str, Depends(get_pay_network)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> JSONResponse:
    try:
        _require_testnet(network)
        rate, source = await _rate(oracle, allow_fallback=True)
    except PayApiError as exc:
        return exc.response()
    return JSONResponse(
        content={
            "network": PAY_NETWORK,
            "sandbox_enabled": True,
            "script_url": SCRIPT_URL,
            "kas_usd_rate": format(rate, "f"),
            "kas_usd_rate_source": source,
            "supported_rails": list(SUPPORTED_RAILS),
        }
    )


@router.post("/sessions", status_code=201, dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY))])
async def create_session(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    validator: Annotated[ValidateSettlementAddress, Depends(get_settlement_validator)],
) -> JSONResponse:
    try:
        _require_testnet(network)
        body = await _parse_body(request, CreateSessionRequest)
        amount = parse_amount_usd(body.amount_usd, demo=body.demo)
        asset, chain = body.settlement_asset.upper(), body.settlement_chain.lower()
        if (asset, chain) not in DIRECT_KAS_RAILS and (asset, chain) not in STABLECOIN_RAILS:
            raise PayApiError(422, "unsupported_rail", f"{rail_label(asset, chain)} is not a supported rail")
        try:
            target = validator(asset, chain, body.settlement_address, network=PAY_NETWORK)
        except PAY_ADDRESSES.settlement_address_error as exc:
            code = getattr(exc, "code", "invalid_settlement_address")
            message = getattr(exc, "message", "settlement_address is not valid for this rail")
            raise PayApiError(422, str(code), str(message)) from None
        settlement_address = _target_str(target, "address", body.settlement_address)
        if (asset, chain) in DIRECT_KAS_RAILS:
            deposit_address = settlement_address
        else:
            deposit_address = get_settings().kasgate_treasury_address
        if not deposit_address.startswith("kaspatest:"):
            raise PayApiError(403, "pay_testnet_only", "deposit address is not a testnet-10 address")
        rate, source = await _rate(oracle, allow_fallback=body.demo)
        quoted = quote_sompi(amount, rate)
        min_output = get_settings().min_output_sompi
        if quoted < min_output:
            raise PayApiError(
                422,
                "amount_below_min_output",
                f"amount_usd quotes {quoted} sompi; a Kaspa payment output must be at least {min_output} sompi",
            )
        now = _now()
        session = PaySession(
            session_id=f"pay_{secrets.token_hex(16)}",
            status="pending",
            network=PAY_NETWORK,
            merchant_id=body.merchant_id,
            item_name=body.item_name,
            sku=body.sku,
            origin_url=body.origin_url,
            amount_usd=format(amount, "f"),
            quoted_sompi=quoted,
            kas_usd_rate=format(rate, "f"),
            kas_usd_rate_source=source,
            settlement_asset=asset,
            settlement_chain=chain,
            settlement_address=settlement_address,
            rail=rail_label(asset, chain),
            deposit_address=deposit_address,
            demo=body.demo,
            created_at=_iso(now),
            expires_at=_iso(now + timedelta(seconds=SESSION_TTL_SECONDS)),
        )
        try:
            stored = await redis.set(
                session_key(session.session_id),
                session.model_dump_json(),
                ex=SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS,
                nx=True,
            )
        except RedisError:
            raise PayApiError(503, "service_unavailable", "session store unavailable") from None
        if not stored:
            raise PayApiError(503, "service_unavailable", "could not allocate a session id; retry")
    except PayApiError as exc:
        return exc.response()
    return JSONResponse(status_code=201, content=_public(session))


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
) -> JSONResponse:
    try:
        _require_testnet(network)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        session = await _load_session(redis, session_id)
    except PayApiError as exc:
        return exc.response()
    return JSONResponse(content=_public(session))


@dataclass
class _TxidClaim:
    txid: str
    session_id: str

    @property
    def shared_value(self) -> str:
        return f"pay:{self.session_id}"


async def _delete_if_held(redis: Redis, key: str, value: str) -> None:
    try:
        if _text(await redis.get(key)) == value:
            await redis.delete(key)
    except RedisError:
        logger.warning("could not release %s", key)


async def _claim_txid(redis: Redis, claim: _TxidClaim) -> None:
    """Lock the txid for this session BEFORE any verification (pay lock, then the proxy's shared replay lock).

    A lock already held by THIS session (an earlier confirm that verified but did not finish) is resumed.
    """
    used = PayApiError(409, "txid_already_used", "this txid has already been used for another payment")
    if await redis.exists(receipt_redis_key(claim.txid)):
        raise used
    pay_key = txid_lock_key(claim.txid)
    if not await redis.set(pay_key, claim.session_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS) and (
        _text(await redis.get(pay_key)) != claim.session_id
    ):
        raise used
    shared_key = shared_tx_lock_key(claim.txid)
    if not await redis.set(shared_key, claim.shared_value, nx=True, ex=REPLAY_LOCK_TTL_SECONDS) and (
        _text(await redis.get(shared_key)) != claim.shared_value
    ):
        await _release_txid(redis, claim)
        raise used


async def _release_txid(redis: Redis, claim: _TxidClaim) -> None:
    """Only after FAILED verification: drop the txid locks this session holds, so a corrected retry can use it."""
    await _delete_if_held(redis, txid_lock_key(claim.txid), claim.session_id)
    await _delete_if_held(redis, shared_tx_lock_key(claim.txid), claim.shared_value)


async def _persist_txid(redis: Redis, claim: _TxidClaim) -> None:
    """Verification passed: the txid locks never expire and are never deleted."""
    await redis.set(txid_lock_key(claim.txid), claim.session_id)
    await redis.set(shared_tx_lock_key(claim.txid), claim.shared_value)


def _l1_failure(exc: Exception) -> PayApiError:
    raw_code = getattr(exc, "code", None)
    raw_message = getattr(exc, "message", None)
    code = raw_code if isinstance(raw_code, str) and raw_code else "l1_verification_failed"
    message = raw_message if isinstance(raw_message, str) and raw_message else "the payment could not be verified"
    if code == "rpc_unavailable" or code.endswith("_unavailable"):
        return PayApiError(503, code, message)
    if code == "pay_testnet_only":
        return PayApiError(403, code, message)
    return PayApiError(402, code, message)


def _check_verification(result: object, txid: str, min_amount_sompi: int) -> None:
    """Defence in depth on whatever the verifier returned (it is expected to raise on any failure)."""
    for name in ("txid", "tx_id"):
        value = getattr(result, name, None)
        if isinstance(value, str) and value.lower() != txid:
            raise PayApiError(402, "l1_txid_mismatch", "verification returned a different txid")
    for name in ("amount_sompi", "received_sompi", "paid_sompi"):
        value = getattr(result, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value < min_amount_sompi:
            raise PayApiError(402, "l1_underpaid", "the payment is below the quoted amount")
    for name in ("verified", "ok", "settled"):
        if getattr(result, name, None) is False:
            raise PayApiError(402, "l1_verification_failed", "the payment could not be verified on L1")


async def _verify_l1(
    redis: Redis, claim: _TxidClaim, session: PaySession, verifier: VerifyPayL1Settlement, engine: Any
) -> None:
    try:
        outcome = verifier(
            claim.txid,
            expected_address=session.deposit_address,
            min_amount_sompi=session.quoted_sompi,
            kaspa_engine=engine,
            expected_network=PAY_NETWORK,
        )
        result = await outcome if inspect.isawaitable(outcome) else outcome
        _check_verification(result, claim.txid, session.quoted_sompi)
    except PayApiError:
        await _release_txid(redis, claim)
        raise
    except (PaymentVerificationError, PAY_ADDRESSES.settlement_address_error) as exc:
        await _release_txid(redis, claim)
        raise _l1_failure(exc) from None
    except Exception:
        logger.exception("L1 verification of %s for %s failed unexpectedly", claim.txid, session.session_id)
        await _release_txid(redis, claim)
        raise PayApiError(503, "l1_unavailable", "the payment could not be verified right now; retry") from None


def _receipt_digest_inputs(session: PaySession, payout: PayoutRecord) -> tuple[str, str]:
    quote = {
        "amount_usd": session.amount_usd,
        "deposit_address": session.deposit_address,
        "merchant_id": session.merchant_id,
        "network": session.network,
        "quoted_sompi": session.quoted_sompi,
        "session_id": session.session_id,
        "settlement_address": session.settlement_address,
        "settlement_asset": session.settlement_asset,
        "settlement_chain": session.settlement_chain,
    }
    request_sha256 = hashlib.sha256(canonical_json(quote).encode("utf-8")).hexdigest()
    response_sha256 = hashlib.sha256(canonical_json(payout.model_dump(mode="json")).encode("utf-8")).hexdigest()
    return request_sha256, response_sha256


def sandbox_ref(session_id: str) -> str:
    """Receipt and payout id of a TN10 demo simulation (domain-separated hash; never a real txid)."""
    return hashlib.sha256(f"{SANDBOX_REF_TAG}\n{session_id}".encode()).hexdigest()


async def _settle(
    redis: Redis,
    session: PaySession,
    *,
    network: str,
    txid: str | None,
    routers: tuple[PayoutRouter, ...],
    now: datetime,
) -> PaySession:
    reference = txid if txid is not None else sandbox_ref(session.session_id)
    evidence = SettlementEvidence(
        session_id=session.session_id,
        network=network,
        settlement_asset=session.settlement_asset,
        settlement_chain=session.settlement_chain,
        settlement_address=session.settlement_address,
        amount_usd=Decimal(session.amount_usd),
        quoted_sompi=session.quoted_sompi,
        txid=txid,
        simulated_ref=None if txid is not None else reference,
    )
    try:
        payout = await select_router(session.settlement_asset, session.settlement_chain, routers).execute(evidence)
    except PayoutNetworkError as exc:
        raise PayApiError(403, exc.code, exc.message) from None
    except PayoutError as exc:
        raise PayApiError(502, exc.code, exc.message) from None
    settled_at = _iso(now)
    request_sha256, response_sha256 = _receipt_digest_inputs(session, payout)
    receipt = sign_receipt(
        get_settings(),
        endpoint_slug=("pay/" if txid is not None else "pay-sandbox/") + session.merchant_id,
        request_sha256=request_sha256,
        response_sha256=response_sha256,
        response_status=200,
        txid=reference,
        settled_at=settled_at,
    )
    if receipt is not None:
        await store_receipt(redis, receipt)
    settled = session.model_copy(
        update={
            "status": "settled",
            "settled_at": settled_at,
            "settlement_kind": "l1" if txid is not None else "sandbox_simulated",
            "txid": txid,
            "payout": payout,
            "receipt": receipt,
        }
    )
    await redis.set(session_key(session.session_id), settled.model_dump_json(), ex=SETTLED_RETENTION_SECONDS)
    return settled


async def _confirm_locked(
    redis: Redis,
    session_id: str,
    txid: str | None,
    network: str,
    verifier: VerifyPayL1Settlement,
    routers: tuple[PayoutRouter, ...],
    engine: Any,
) -> PaySession:
    lock = session_lock_key(session_id)
    token = secrets.token_hex(16)
    if not await redis.set(lock, token, nx=True, ex=SESSION_LOCK_TTL_SECONDS):
        raise PayApiError(409, "confirm_in_progress", "another confirmation of this session is in progress")
    try:
        session = await _load_session(redis, session_id)
        _check_confirmable(session, _now())
        if txid is not None:
            claim = _TxidClaim(txid=txid, session_id=session_id)
            await _claim_txid(redis, claim)
            await _verify_l1(redis, claim, session, verifier, engine)
            await _persist_txid(redis, claim)
        return await _settle(redis, session, network=network, txid=txid, routers=routers, now=_now())
    finally:
        await _delete_if_held(redis, lock, token)


@router.post("/sessions/{session_id}/confirm", dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY))])
async def confirm_session(
    session_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    verifier: Annotated[VerifyPayL1Settlement, Depends(get_l1_verifier)],
    routers: Annotated[tuple[PayoutRouter, ...], Depends(get_payout_routers)],
    engine: Annotated[Any, Depends(get_pay_engine)],
) -> JSONResponse:
    try:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        body = await _parse_body(request, ConfirmRequest)
        txid = body.txid.lower() if body.txid is not None else None
        if (txid is None) == (not body.sandbox_simulate):
            raise PayApiError(422, "confirm_mode_invalid", "send exactly one of txid or sandbox_simulate=true")
        if body.sandbox_simulate and network != PAY_NETWORK:
            raise PayApiError(403, "sandbox_simulate_forbidden", "sandbox_simulate is testnet-10 only")
        _require_testnet(network)
        session = await _load_session(redis, session_id)
        _check_confirmable(session, _now())
        if body.sandbox_simulate and not session.demo:
            raise PayApiError(403, "sandbox_simulate_forbidden", "sandbox_simulate needs a demo session on testnet-10")
        settled = await _confirm_locked(redis, session_id, txid, network, verifier, routers, engine)
    except PayApiError as exc:
        return exc.response()
    except RedisError:
        return PayApiError(503, "service_unavailable", "session store unavailable").response()
    return JSONResponse(content=_public(settled))
