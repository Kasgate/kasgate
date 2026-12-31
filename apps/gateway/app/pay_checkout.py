"""KasGate Pay checkout API (KCOS-19): hosted USD checkout sessions settled on Kaspa L1 (kaspa:mainnet or testnet-10).

Endpoints (kaspa:mainnet and kaspa:testnet-10; any other network answers 403 "pay_network_unsupported").
Sandbox flows (demo sessions, demo stablecoin rails, sandbox_simulate) exist on kaspa:testnet-10 only and are refused
with 403 on kaspa:mainnet; GET /v1/pay/config reports "sandbox_enabled": false there.

* GET  /v1/pay/config                        - network, script URL, KAS/USD rate and the supported rails.
* POST /v1/pay/sessions                      - quote an immutable server-side session (201, 15 minute expiry).
* GET  /v1/pay/sessions/{session_id}         - session state, plus the payout and receipt once settled.
* POST /v1/pay/sessions/{session_id}/confirm - settle with an L1 txid, or a TN10 demo simulation (200).

Security invariants of /confirm:

1. The body is {txid} or {sandbox_simulate: true} only (extra="forbid"); amount, quote and settlement fields can only
   come from the stored session.
2. Every session quotes a unique amount: the USD quote plus a random 1..9999 sompi payment-id nonce. An L1 payment
   must pay EXACTLY "quoted_sompi" to the deposit address, in a block no older than the session ("created_at_daa"),
   so a payment for one session (or an old UTXO) cannot settle another one.
3. "SET kasgate:pay:session:lock:<id> NX EX" serialises confirms of one session; "SET kasgate:pay:session:settled:<id>
   NX" right before settlement guarantees one settlement and one payout even if that lock expired mid-verification.
4. Kyle's rule: the txid is locked BEFORE it is verified ("SET kasgate:pay:txid:<txid> NX" and the replay lock shared
   with the proxy, "kasgate:tx:<txid>"). The locks are deleted ONLY when verification fails; once it passes they are
   permanent. A txid already recorded in "settlements" or "prepaid_deposits" is refused (read-only SELECT).
5. sandbox_simulate is accepted only on kaspa:testnet-10 for a session created with demo=true. Demo sessions quoted
   with the fallback rate can settle only by simulation.
6. Receipts: a production kasgate-receipt-v1 (stored, GET /v1/receipts/{txid}) for non-demo sessions, with
   endpoint_slug "pay/<merchant_id>" only when the creator authenticated as that merchant (else
   "pay-unverified/<merchant_id>"). Demo/sandbox sessions get a receipt signed under the separate
   "KasGate-Pay-Sandbox-Receipt-v1" tag with a key derived from (and distinct from) the production key, marked
   payment_kind "sandbox" and never stored for GET /v1/receipts.

Settlement-address validation and L1 verification come from app.pay_addresses (owned by 02). Until that module is on
main, a local testnet-10 shim with the same call signatures and result fields is used (PAY_ADDRESSES_SOURCE).

Stablecoin rails are NON-CUSTODIAL (Wave 4C): KasGate never takes a deposit, so no stablecoin session is ever paid to
the treasury.

7. A live (non-demo) usdc:base / usdt:trc20 session IS a stablecoin settlement (app.pay_routes / app.swap): it is
   opened with the merchant's API key, needs the buyer's own Kaspa "buyer_refund_address", enforces the Beta caps
   ($250 per checkout, $2,500 per merchant per day, $10,000 globally per day), creates the provider's fixed-rate swap
   order and returns the buyer's ONE atomic 2-output Kaspa transaction in "stablecoin_settlement": Output 1 (the exact
   swap input to the provider's deposit address) and Output 2 (the protocol fee to the treasury). Its confirm binds the
   buyer's txid to the settlement (txid locked BEFORE verification, both outputs verified exactly) and closes the
   direct-KAS path, so the session can never settle twice. The merchant is paid in USDC / USDT by the provider; the
   settlement finishes only once that payout is proven on its destination chain (app.swap.poller syncs it).
8. Other stablecoin rails (and every demo stablecoin session) are TN10 sandbox simulations only: a txid is refused.
"""

import asyncio
import contextvars
import hashlib
import hmac
import importlib
import inspect
import json
import logging
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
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
from sqlalchemy import delete, exists, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bip340 import public_key_from_secret, sign_schnorr, tagged_hash
from app.config import SOMPI_PER_KAS, get_settings
from app.deps import RateProvider, get_oracle, get_redis, get_sessionmaker
from app.models import Merchant, PayLink, PayOrder, PrepaidDeposit, Settlement, StablecoinSettlement
from app.oracle import OracleUnavailableError
from app.pay_orders import (
    EVENT_KAS_CONFIRMED,
    EVENT_RECONCILED,
    EVENT_STABLECOIN_SETTLED,
    MAX_LINE_ITEMS,
    RATE_LOCK_SECONDS,
    SETTLEMENT_MODE_L1,
    SETTLEMENT_MODE_SANDBOX,
    LineItem,
    OrderPersistenceError,
    PayLinkAlreadyCompletedError,
    complete_link_for_session,
    enqueue_payment_expired,
    itemized_receipt_fields,
    kas_str,
    line_items_total,
    order_event_data,
    pay_figures,
    persist_order,
    receipt_id_for,
    sign_itemized_receipt,
    single_use_link_completed_by_other,
    usd_of_sompi,
    usd_str,
)
from app.pay_router import (
    DIRECT_KAS_RAILS,
    DIRECT_KUSDT_RAILS,
    PAY_NETWORK,
    PAY_NETWORKS,
    STABLECOIN_RAILS,
    TESTNET_PAY_NETWORK,
    PayoutError,
    PayoutNetworkError,
    PayoutRecord,
    PayoutRouter,
    SettlementEvidence,
    as_pay_network,
    default_routers,
    is_sandbox_network,
    rail_label,
    select_router,
)
from app.pay_routes import (
    StablecoinApiError,
    bind_stablecoin_payment,
    bound_stablecoin_payment,
    expire_unpaid_settlement,
    open_stablecoin_settlement,
    public_swap_message,
    resolve_buyer_verifier,
    resolve_destination_verifier,
    resolve_swap_router,
    settlement_out,
)
from app.payments import PaymentVerificationError
from app.proxy import REPLAY_LOCK_TTL_SECONDS
from app.proxy import lock_key as shared_tx_lock_key
from app.receipts import (
    RECEIPT_SCHEME,
    KusdtSettlementBlock,
    receipt_redis_key,
    sign_receipt,
    signing_secret,
    store_receipt,
)
from app.schemas import StablecoinSettlementOut
from app.security import API_KEY_PREFIX, RateLimit, hash_api_key, limit_by_ip
from app.settlement_verifier.kusdt_l1 import (
    KUSDT_DECIMALS,
    TN10_KUSDT_COVENANT_ID,
    KusdtL1Verifier,
    KusdtTransferProof,
    RestKusdtTxLookup,
)
from app.swap.caps import check_single_checkout
from app.swap.types import StablecoinRail, SwapError
from app.x402_v2 import canonical_json

logger = logging.getLogger("kasgate.pay")

# Default public origin of the KasGate web app, which serves /pay/v1/auto.js.
DEFAULT_WEB_ORIGIN: Final = "https://kasgate.app"
AUTO_JS_PATH: Final = "/pay/v1/auto.js"
SESSION_TTL_SECONDS: Final = 900
# Expired sessions stay readable for an hour so /confirm can answer 410 rather than 404.
EXPIRED_RETENTION_SECONDS: Final = 3600
SETTLED_RETENTION_SECONDS: Final = 86_400
SESSION_LOCK_TTL_SECONDS: Final = 120
VERIFY_TIMEOUT_SECONDS: float = 30.0
DAA_LOOKUP_TIMEOUT_SECONDS: float = 3.0
MAX_BODY_BYTES: Final = 8192
PAYMENT_NONCE_MAX_SOMPI: Final = 999_999
QUOTE_RESERVE_ATTEMPTS: Final = 16
FALLBACK_KAS_USD_RATE: Final = Decimal("0.10000000")
AMOUNT_MIN_USD: Final = Decimal("0.01")
AMOUNT_MAX_USD: Final = Decimal("10000.00")
DEMO_AMOUNT_MIN_USD: Final = Decimal("0.50")
DEMO_AMOUNT_MAX_USD: Final = Decimal("250.00")
SANDBOX_REF_TAG: Final = "kasgate-pay-sandbox-v1"
SANDBOX_RECEIPT_TAG: Final = "KasGate-Pay-Sandbox-Receipt-v1"
SANDBOX_KEY_DOMAIN: Final = b"kasgate-pay-sandbox-key:"
NO_STORE: Final = {"Cache-Control": "no-store"}

SESSION_KEY_PREFIX: Final = "kasgate:pay:session:"
SESSION_LOCK_PREFIX: Final = "kasgate:pay:session:lock:"
SESSION_SETTLED_PREFIX: Final = "kasgate:pay:session:settled:"
SESSION_SCAN_PREFIX: Final = "kasgate:pay:session:scan:"
ACTIVE_QUOTE_PREFIX: Final = "kasgate:pay:active_quote:"
TXID_LOCK_PREFIX: Final = "kasgate:pay:txid:"
SESSION_SCAN_COOLDOWN_SECONDS: Final = 2
AUTO_CONFIRM_SCAN_TIMEOUT_SECONDS: float = 5.0
MAX_BASELINE_TXIDS: Final = 1_000

_SESSION_ID_RE: Final = re.compile(r"^pay_[0-9a-f]{32}$")
_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_AMOUNT_RE: Final = re.compile(r"^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_REFERENCE_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9_.:/#-]{0,127}$"
PAYER_LOOKUP_TIMEOUT_SECONDS: float = 3.0

# Live (non-custodial) stablecoin checkout rails: (asset, chain) -> the swap router's rail.
SWAP_CHECKOUT_RAILS: Final[dict[tuple[str, str], StablecoinRail]] = {
    ("USDC", "base"): StablecoinRail.BASE_USDC,
    ("USDT", "base"): StablecoinRail.BASE_USDT,
    ("USDT", "bnb"): StablecoinRail.BNB_USDT,
    ("USDT", "solana"): StablecoinRail.SOLANA_USDT,
}
# Retired rails: refused for new checkout sessions (historical sessions stay readable).
# USDC on Solana is removed (USDC on Base is the only USDC rail), like USDT on TRON.
RETIRED_CHECKOUT_RAILS: Final[frozenset[tuple[str, str]]] = frozenset(
    {("USDT", "trc20"), ("TRON", "usdt"), ("USDC", "solana"), ("SOLANA", "usdc"), ("USDC", "sol")}
)
# Mainnet Beta coming-soon stablecoin rails: none left (USDT on Base is live). Kept so the refusal path stays in
# place for any future rail; coming-soon rails are not listed in GET /v1/pay/config and are refused for new sessions.
COMING_SOON_CHECKOUT_RAILS: Final[frozenset[tuple[str, str]]] = frozenset()
# kUSDT on Kaspa L1 (experimental, coming soon): kusdt:kaspa, kaspa:kusdt, or bare kusdt in either field.
KUSDT_IDENTIFIERS: Final[frozenset[str]] = frozenset({"kusdt:kaspa", "kaspa:kusdt", "kusdt"})


def is_kusdt_request(asset: str, chain: str) -> bool:
    """True when a (trimmed, case-insensitive) settlement pair names the coming-soon kUSDT rail."""
    a, c = asset.strip().lower(), chain.strip().lower()
    return a in KUSDT_IDENTIFIERS or c in KUSDT_IDENTIFIERS or f"{a}:{c}" in KUSDT_IDENTIFIERS


LINK_SESSION_CONTEXT: contextvars.ContextVar["LinkSessionContext | None"] = contextvars.ContextVar(
    "kasgate_pay_link_session", default=None
)

RATE_LIMIT_PAY: Final = RateLimit("pay_checkout", "rl_unpaid_proxy_per_minute", 60)

router = APIRouter(prefix="/v1/pay", tags=["pay"])
# Rails reported by GET /v1/pay/config: the live rails only (Direct KAS and USDC on Base). Coming-soon rails are
# never reported as supported; creating a session on them is still refused with 422 unsupported_rail.
LIVE_CONFIG_RAILS: Final[tuple[str, ...]] = ("kas:kaspa", "usdc:base", "usdt:base", "usdt:bnb", "usdt:solana")
TN10_LIVE_CONFIG_RAILS: Final[tuple[str, ...]] = (
    "kas:kaspa",
    "kusdt:kaspa",
    "usdc:base",
    "usdt:base",
    "usdt:bnb",
    "usdt:solana",
)
KUSDT_UNITS_PER_TOKEN: Final = 10**KUSDT_DECIMALS


def config_rails_for_network(network: str) -> tuple[str, ...]:
    """Supported Pay rails for GET /v1/pay/config: kusdt:kaspa is enabled on kaspa:testnet-10 only."""
    return TN10_LIVE_CONFIG_RAILS if network == TESTNET_PAY_NETWORK else LIVE_CONFIG_RAILS


def usd_to_kusdt_units(amount_usd: Decimal) -> int:
    """Convert a positive 2-decimal USD amount to exact 6-decimal kUSDT integer base units (zero float math)."""
    if isinstance(amount_usd, bool) or not isinstance(amount_usd, Decimal) or not amount_usd.is_finite():
        raise PayApiError(422, "invalid_amount", "amount_usd must be a finite decimal")
    scaled = amount_usd * Decimal(KUSDT_UNITS_PER_TOKEN)
    if scaled != scaled.to_integral_value() or scaled <= 0:
        raise PayApiError(422, "invalid_amount", "amount_usd must convert to a positive integer kUSDT unit amount")
    return int(scaled)


def kusdt_output_lock_key(txid: str, output_index: int) -> str:
    return f"{TXID_LOCK_PREFIX}kusdt:{txid}:{output_index}"


def session_key(session_id: str) -> str:
    return f"{SESSION_KEY_PREFIX}{session_id}"


def session_lock_key(session_id: str) -> str:
    return f"{SESSION_LOCK_PREFIX}{session_id}"


def session_settled_key(session_id: str) -> str:
    return f"{SESSION_SETTLED_PREFIX}{session_id}"


def session_scan_key(session_id: str) -> str:
    return f"{SESSION_SCAN_PREFIX}{session_id}"


def active_quote_key(deposit_address: str, quoted_sompi: int) -> str:
    return f"{ACTIVE_QUOTE_PREFIX}{deposit_address}:{quoted_sompi}"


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


class ShimSettlementAddressError(ValueError):
    """Shim stand-in for app.pay_addresses.SettlementAddressError: stable code plus a message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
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
    """Same fields as app.pay_addresses.L1SettlementVerification (PR #90) plus min_block_daa_score."""

    verified: bool
    txid: str
    paid_sompi: int
    expected_address: str
    confirmations_or_accepted: bool
    reason: str
    min_block_daa_score: int | None = None


_B58_ALPHABET: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EVM_CHAINS: Final = frozenset({"base", "bnb"})
_KECCAK_RC: Final = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)  # fmt: skip
_KECCAK_ROT: Final = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)  # fmt: skip
_MASK64: Final = (1 << 64) - 1


def _rotl64(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (64 - shift))) & _MASK64 if shift else value


def _keccak256(data: bytes) -> bytes:
    """Original Keccak-256 (Ethereum, domain byte 0x01), for EIP-55 checksums."""
    rate = 136
    padded = bytearray(data) + b"\x01"
    padded.extend(b"\x00" * (-len(padded) % rate))
    padded[-1] |= 0x80
    state = [0] * 25
    for offset in range(0, len(padded), rate):
        for lane in range(rate // 8):
            state[lane] ^= int.from_bytes(padded[offset + 8 * lane : offset + 8 * lane + 8], "little")
        for constant in _KECCAK_RC:
            column = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20] for x in range(5)]
            for x in range(5):
                delta = column[(x - 1) % 5] ^ _rotl64(column[(x + 1) % 5], 1)
                for y in range(5):
                    state[x + 5 * y] ^= delta
            moved = [0] * 25
            for x in range(5):
                for y in range(5):
                    moved[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl64(state[x + 5 * y], _KECCAK_ROT[x][y])
            for y in range(5):
                row = moved[5 * y : 5 * y + 5]
                for x in range(5):
                    state[x + 5 * y] = row[x] ^ (~row[(x + 1) % 5] & row[(x + 2) % 5] & _MASK64)
            state[0] ^= constant
    return b"".join(lane.to_bytes(8, "little") for lane in state[:4])


def _eip55(body: str) -> str:
    lowered = body.lower()
    digest = _keccak256(lowered.encode("ascii")).hex()
    return "".join(c.upper() if c.isalpha() and int(digest[i], 16) >= 8 else c for i, c in enumerate(lowered))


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
    """Testnet-10 settlement address checks (Kaspa, EIP-55 EVM, Solana, Tron) with app.pay_addresses' signature."""
    if network != PAY_NETWORK:
        raise ShimSettlementAddressError("unsupported_network", "KasGate Pay is testnet-10 only")
    rail = (asset, chain)
    if rail not in DIRECT_KAS_RAILS and rail not in STABLECOIN_RAILS:
        raise ShimSettlementAddressError("unsupported_rail", f"{asset}:{chain} is not a supported settlement rail")
    if (
        not address
        or len(address) > 128
        or not address.isascii()
        or any(not c.isprintable() or c.isspace() for c in address)
    ):
        raise ShimSettlementAddressError("invalid_settlement_address", "settlement_address is malformed")
    canonical = address
    if chain == "kaspa":
        if address.startswith("kaspa:"):
            raise ShimSettlementAddressError("mainnet_address_rejected", "mainnet Kaspa addresses are refused")
        if not address.startswith("kaspatest:") or not _shim_kaspa_address_ok(address):
            raise ShimSettlementAddressError(
                "invalid_kaspa_address", "settlement_address is not a valid kaspatest: address"
            )
    elif chain in _EVM_CHAINS:
        if not _EVM_RE.fullmatch(address) or int(address[2:], 16) in (0, 0xDEAD):
            raise ShimSettlementAddressError("invalid_evm_address", "settlement_address is not an EVM address")
        body = address[2:]
        letters = [c for c in body if c.isalpha()]
        checksum = _eip55(body)
        if any(c.islower() for c in letters) and any(c.isupper() for c in letters) and body != checksum:
            raise ShimSettlementAddressError("invalid_checksum", "the EIP-55 checksum does not match")
        canonical = "0x" + checksum
    elif chain == "solana":
        decoded = _b58decode(address)
        if decoded is None or len(decoded) != 32 or not any(decoded):
            raise ShimSettlementAddressError("invalid_payload_length", "settlement_address is not a Solana address")
    else:
        decoded = _b58decode(address)
        if (
            decoded is None
            or len(decoded) != 25
            or decoded[0] != 0x41
            or hashlib.sha256(hashlib.sha256(decoded[:21]).digest()).digest()[:4] != decoded[21:]
        ):
            raise ShimSettlementAddressError("invalid_checksum", "settlement_address is not a Tron address")
    return ShimValidatedSettlementTarget(asset=asset, chain=chain, address=canonical, network=network)


def _entry_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


async def shim_verify_pay_l1_settlement(
    txid: str,
    *,
    expected_address: str,
    min_amount_sompi: int,
    kaspa_engine: Any,
    expected_network: str = PAY_NETWORK,
) -> ShimL1SettlementVerification:
    """Accepted-on-L1 check via the node UTXO index, mirroring PR #90's result shape (never raises)."""

    def result(reason: str, paid: int = 0, daa: int | None = None) -> ShimL1SettlementVerification:
        return ShimL1SettlementVerification(
            verified=reason == "verified",
            txid=txid,
            paid_sompi=paid,
            expected_address=expected_address,
            confirmations_or_accepted=paid > 0,
            reason=reason,
            min_block_daa_score=daa,
        )

    if expected_network != PAY_NETWORK:
        return result("network_mismatch")
    lookup = getattr(kaspa_engine, "utxos_for_address", None)
    if lookup is None:
        return result("engine_error")
    try:
        entries = await lookup(expected_address)
    except PaymentVerificationError:
        return result("rpc_unavailable")
    except Exception:
        return result("engine_error")
    paid = 0
    daa_scores: list[int] = []
    for entry in entries if isinstance(entries, list) else []:
        outpoint = entry.get("outpoint") if isinstance(entry, dict) else None
        utxo = entry.get("utxoEntry") if isinstance(entry, dict) else None
        if not isinstance(outpoint, dict) or not isinstance(utxo, dict):
            continue
        entry_txid = outpoint.get("transactionId")
        if not isinstance(entry_txid, str) or entry_txid.lower() != txid:
            continue
        amount = _entry_int(utxo.get("amount"))
        if amount is None or amount < 0:
            return result("engine_error")
        paid += amount
        daa = _entry_int(utxo.get("blockDaaScore"))
        if daa is not None:
            daa_scores.append(daa)
    if paid == 0:
        return result("tx_not_found")
    lowest = min(daa_scores) if daa_scores else None
    if paid < min_amount_sompi:
        return result("underpaid", paid, lowest)
    return result("verified", paid, lowest)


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


def get_kusdt_verifier() -> KusdtL1Verifier | None:
    """Return a Testnet 10 kUSDT L1 verifier when running on kaspa:testnet-10, else None (Mainnet fails closed)."""
    settings = get_settings()
    if settings.kaspa_network != TESTNET_PAY_NETWORK:
        return None
    lookup = RestKusdtTxLookup(
        network=TESTNET_PAY_NETWORK,
        base_url=settings.kaspa_rest_url or None,
    )
    return KusdtL1Verifier(lookup, min_daa_depth=settings.kusdt_tn10_min_daa_depth)


PayerLookup = Callable[[str], Awaitable[str | None]]


def get_payer_lookup(request: Request) -> PayerLookup | None:
    """Best-effort payer address lookup (first input's previous outpoint); None when not wired (tests, no client)."""
    lookup = getattr(request.app.state, "pay_payer_lookup", None)
    return lookup if callable(lookup) else None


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
        return JSONResponse(
            status_code=self.status_code, content={"error": self.code, "message": self.message}, headers=NO_STORE
        )


def _not_found() -> PayApiError:
    return PayApiError(404, "session_not_found", "no such checkout session")


@dataclass(frozen=True)
class LinkSessionContext:
    """Set by the public payment-link route while it opens a checkout session through create_session."""

    body: "CreateSessionRequest"
    pay_link_id: str | None
    trusted_merchant: bool


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    merchant_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    item_name: str | None = Field(default=None, min_length=1, max_length=200)
    sku: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
    amount_usd: str | None = Field(default=None, min_length=1, max_length=16)
    # Local-currency price. Send either amount_usd or fiat_amount with fiat_currency.
    fiat_amount: str | None = Field(default=None, min_length=1, max_length=20)
    fiat_currency: str | None = Field(default=None, min_length=3, max_length=8)
    settlement_asset: str = Field(pattern=r"^[A-Za-z]{2,10}$")
    settlement_chain: str = Field(pattern=r"^[A-Za-z0-9]{2,16}$")

    @field_validator("settlement_asset", "settlement_chain", mode="before")
    @classmethod
    def _trim_rail(cls, value: object) -> object:
        # Surrounding whitespace never changes which rail is meant; trim so " trc20" is judged like "trc20".
        return value.strip() if isinstance(value, str) else value

    settlement_address: str = Field(min_length=1, max_length=128)
    origin_url: str | None = Field(default=None, min_length=1, max_length=2048)
    demo: bool = False
    # Wave 3 merchant ops (all optional, backward compatible): order matching, itemized receipts, refund destination.
    order_id: str | None = Field(default=None, pattern=_REFERENCE_PATTERN)
    invoice_id: str | None = Field(default=None, pattern=_REFERENCE_PATTERN)
    line_items: list[LineItem] | None = Field(default=None, min_length=1, max_length=MAX_LINE_ITEMS)
    customer_refund_address: str | None = Field(default=None, min_length=1, max_length=128)
    # Wave 4C: the buyer's own Kaspa address the swap provider refunds to (live usdc:base / usdt:trc20 checkout only).
    buyer_refund_address: str | None = Field(default=None, min_length=1, max_length=128)
    # Optional kUSDT covenant_id (Testnet 10 kusdt:kaspa only; Mainnet or mismatched values fail closed with 422).
    covenant_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")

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


class StablecoinCheckoutOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    role: Literal["swap_deposit", "protocol_fee"]
    address: str
    amount_sompi: int = Field(ge=1)


class StablecoinBetaCaps(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    max_checkout_usd: str
    daily_merchant_cap_usd: str
    daily_global_cap_usd: str


class StablecoinCheckout(BaseModel):
    """The non-custodial settlement of a live stablecoin session: the buyer's ONE atomic 2-output Kaspa transaction
    (Output 1: swap input to the provider's deposit address, Output 2: protocol fee to the treasury; the buyer pays
    all) and its 3 reconciliation hashes once known."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    settlement_id: str
    rail: str
    provider: str
    status: str
    fee_bearer: Literal["buyer"] = "buyer"
    merchant_payout_usd: str
    merchant_payout_address: str
    deposit_address: str
    swap_input_sompi: int = Field(ge=1)
    treasury_address: str
    protocol_fee_sompi: int = Field(ge=0)
    total_buyer_sompi: int = Field(ge=1)
    outputs: list[StablecoinCheckoutOutput]
    buyer_refund_address: str
    quote_expires_at: str
    beta_caps: StablecoinBetaCaps
    swap_order_id: str
    buyer_kas_txid: str | None = None
    swap_tx_hash: str | None = None
    merchant_stablecoin_tx_hash: str | None = None
    error_code: str | None = None


class PaySession(BaseModel):
    """The immutable server-side quote, plus the settlement result once settled. Stored as JSON in Redis."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    session_id: str = Field(pattern=r"^pay_[0-9a-f]{32}$")
    # Wave 4C: a live stablecoin session is "processing" once the buyer's txid is bound and until its payout is
    # verified on the destination chain; "failed" / "refunded" / "expired" if the settlement ends without settling.
    status: Literal["pending", "processing", "settled", "failed", "refunded", "expired"]
    network: Literal["kaspa:testnet-10", "kaspa:mainnet"]
    merchant_id: str
    merchant_authenticated: bool
    item_name: str | None
    sku: str | None
    origin_url: str | None
    amount_usd: str
    quoted_sompi: int = Field(ge=1)
    kas_usd_rate: str
    kas_usd_rate_source: Literal["oracle", "fallback"]
    # Local-currency pricing snapshot. None on sessions stored before this release.
    fiat_currency: str | None = None
    fiat_amount: str | None = None
    usd_fiat_rate: str | None = None
    filing_currency: str | None = None
    kas_filing_rate_at_sale: str | None = None
    settlement_currency: str | None = None
    settlement_currency_note: str | None = None
    settlement_asset: str
    settlement_chain: str
    settlement_address: str
    rail: str
    deposit_address: str
    demo: bool
    created_at: str
    created_at_daa: int | None
    expires_at: str
    settled_at: str | None = None
    settlement_kind: Literal["l1", "sandbox_simulated"] | None = None
    txid: str | None = None
    payout: PayoutRecord | None = None
    receipt: dict[str, Any] | None = None
    # Wave 3 merchant ops. Defaults keep sessions stored before this release readable.
    order_id: str | None = None
    invoice_id: str | None = None
    line_items: list[LineItem] | None = None
    customer_refund_address: str | None = None
    reconciliation_status: Literal[
        "pending", "kas_confirmed", "stablecoin_settled", "reconciled", "needs_reconciliation"
    ] = "pending"
    rate_locked_at: str | None = None
    rate_expires_at: str | None = None
    rate_lock_seconds: int | None = None
    receipt_id: str | None = None
    platform_fee_sompi: int | None = None
    # Fee schedule v2: the Pay rate applied (75 bps default, 0 = launch tier) and the route: direct L1 at >= 26.67 KAS,
    # vault / voucher below it (app.fees). None on sessions stored before this release.
    platform_fee_bps: int | None = None
    settlement_route: Literal["direct_l1", "vault_voucher"] | None = None
    platform_fee_kas: str | None = None
    platform_fee_usd: str | None = None
    net_settlement_sompi: int | None = None
    net_settlement_kas: str | None = None
    net_settlement_usd: str | None = None
    payer_address: str | None = None
    kas_tx_id: str | None = None
    settlement_tx_hash: str | None = None
    settlement_mode: Literal["l1", "tn10_sandbox"] | None = None
    itemized_receipt: dict[str, Any] | None = None
    # Wave 4C: set only on a live (non-custodial) stablecoin session.
    stablecoin_settlement: StablecoinCheckout | None = None
    # Testnet 10 kUSDT (KCC-20) direct L1 settlement instructions and verified receipt block (omitted on other rails).
    covenant_id: str | None = None
    token_decimals: int | None = None
    amount_token_units: int | None = None
    kusdt_settlement: dict[str, Any] | None = None
    # Pay v2: the payment link this session was opened from (internal; not part of the session response).
    pay_link_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    # Pay v2: sompi still missing after an underpaid L1 payment attempt (0 = none).
    # Pay v2 response fields: computed per response by _session_response, never stored meaningfully.
    display_state: (
        Literal["ready_to_pay", "payment_detected", "confirmed", "quote_expired", "underpaid", "failed", "refunded"]
        | None
    ) = None
    underpaid_sompi: int = Field(default=0, ge=0)
    underpaid_amount_sompi: int = Field(default=0, ge=0)
    # Pay v2: how many times this session's quote was refreshed (internal).
    refresh_count: int = Field(default=0, ge=0)
    # Pay v2: unspent txids already on deposit_address at session creation (internal; never auto-confirm).
    baseline_txids: list[str] = Field(default_factory=list)
    # Pay v2: True only when the creation-time baseline snapshot succeeded without truncation (internal).
    # Older sessions default to False, so auto-confirm then requires a strictly newer block DAA score.
    baseline_complete: bool = False


def _summarize(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False, include_context=False)[:5]:
        loc = ".".join(str(part) for part in error["loc"])[:64] or "body"
        parts.append(f"{loc}: {error['msg']}")
    return "; ".join(parts)


def _too_large() -> PayApiError:
    return PayApiError(413, "payload_too_large", f"request body must be at most {MAX_BODY_BYTES} bytes")


async def _read_capped(request: Request) -> bytes:
    """The request body, streamed with a hard cap (chunked uploads without Content-Length included)."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise _too_large()
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > MAX_BODY_BYTES:
            raise _too_large()
    return bytes(buffer)


async def _parse_body[M: BaseModel](request: Request, model: type[M]) -> M:
    raw = await _read_capped(request)
    try:
        payload = json.loads(raw) if raw else {}
    except (ValueError, RecursionError):
        raise PayApiError(400, "invalid_json", "request body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise PayApiError(422, "invalid_request", "request body must be a JSON object")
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


def payment_nonce_sompi() -> int:
    """The per-session payment id added to the quote: uniformly random in 1..999999 sompi (under 0.01 KAS)."""
    return secrets.randbelow(PAYMENT_NONCE_MAX_SOMPI) + 1


async def _reserve_quote(redis: Redis, deposit_address: str, base_quote: int, session_id: str) -> int:
    """Pick a random payment-id nonce whose (deposit_address, quoted_sompi) no other live session holds.

    The reservation "SET kasgate:pay:active_quote:<address>:<quoted> <session_id> NX EX <session ttl + retention>"
    is atomic, so two concurrent sessions paying the same address never share a quoted amount. Up to
    QUOTE_RESERVE_ATTEMPTS fresh nonces are tried; 503 if every one is taken.
    """
    for _ in range(QUOTE_RESERVE_ATTEMPTS):
        quoted = base_quote + payment_nonce_sompi()
        try:
            reserved = await redis.set(
                active_quote_key(deposit_address, quoted),
                session_id,
                nx=True,
                ex=SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS,
            )
        except RedisError:
            raise PayApiError(503, "service_unavailable", "session store unavailable") from None
        if reserved:
            return quoted
    raise PayApiError(503, "quote_unavailable", "could not allocate a unique payment amount; retry")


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


async def _current_daa(engine: Any) -> int | None:
    """The node's virtual DAA score at session creation, or None when the engine cannot tell (never fails)."""
    lookup = getattr(engine, "virtual_daa_score", None)
    if lookup is None:
        return None
    try:
        async with asyncio.timeout(DAA_LOOKUP_TIMEOUT_SECONDS):
            value = await lookup()
    except Exception:
        logger.warning("virtual DAA score unavailable for a KasGate Pay session", exc_info=True)
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


async def _snapshot_baseline_utxos(engine: Any, address: str) -> tuple[list[str], int | None, bool]:
    """Snapshot currently unspent txids and max observed blockDaaScore on address at session creation (fail-open).

    The third value is True only when the node answered with a list and every entry was readable and no more than
    MAX_BASELINE_TXIDS distinct txids existed, so the stored baseline is complete."""
    lookup = getattr(engine, "utxos_for_address", None)
    if lookup is None:
        return [], None, False
    try:
        async with asyncio.timeout(DAA_LOOKUP_TIMEOUT_SECONDS):
            entries = await lookup(address)
    except Exception:
        logger.warning("baseline UTXO snapshot unavailable for a KasGate Pay session", exc_info=True)
        return [], None, False
    if not isinstance(entries, list):
        return [], None, False
    txids: list[str] = []
    seen: set[str] = set()
    max_daa: int | None = None
    complete = True
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        outpoint = entry.get("outpoint")
        utxo = entry.get("utxoEntry")
        if not isinstance(outpoint, dict) or not isinstance(utxo, dict):
            complete = False
            continue
        raw_txid = outpoint.get("transactionId")
        txid = raw_txid.lower() if isinstance(raw_txid, str) else ""
        if not _TXID_RE.fullmatch(txid):
            complete = False
            continue
        if txid not in seen:
            seen.add(txid)
            if len(txids) < MAX_BASELINE_TXIDS:
                txids.append(txid)
        daa = _entry_int(utxo.get("blockDaaScore"))
        if daa is not None and daa > 0 and (max_daa is None or daa > max_daa):
            max_daa = daa
    if len(seen) > MAX_BASELINE_TXIDS:
        complete = False
    return txids, max_daa, complete


def _require_pay_network(network: str) -> None:
    """KasGate Pay runs on kaspa:mainnet and kaspa:testnet-10; any other configured network is refused (403)."""
    if network not in PAY_NETWORKS:
        raise PayApiError(403, "pay_network_unsupported", "KasGate Pay runs on kaspa:mainnet and kaspa:testnet-10 only")


def _require_testnet(network: str) -> None:
    """Sandbox / simulated / demo flows: testnet-10 only, never on kaspa:mainnet (403)."""
    if not is_sandbox_network(network):
        raise PayApiError(
            403, "pay_testnet_only", "sandbox and simulated payments are available on kaspa:testnet-10 only"
        )


def kaspa_address_prefix(network: str) -> str:
    """The Kaspa address prefix of a Pay network: "kaspa:" on mainnet, "kaspatest:" on testnet-10."""
    return "kaspa:" if network == "kaspa:mainnet" else "kaspatest:"


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value if isinstance(value, str) else None


def _target_str(target: object, name: str, default: str) -> str:
    value = getattr(target, name, None)
    return value if isinstance(value, str) and value else default


async def _merchant_authenticated(request: Request, merchant_id: str, maker: async_sessionmaker[AsyncSession]) -> bool:
    """True only when "Authorization: Bearer kg_<api key>" belongs to the active merchant named by merchant_id.

    No Authorization header: False (an unverified session). A bad key: 401. Another merchant's key: 403.
    """
    header = request.headers.get("authorization")
    if header is None:
        return False
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token.startswith(API_KEY_PREFIX) or not token.isascii() or len(token) > 256:
        raise PayApiError(401, "invalid_api_key", "Authorization must be 'Bearer kg_<merchant API key>'")
    digest = hash_api_key(token)
    try:
        async with maker() as db:
            merchant = (await db.execute(select(Merchant).where(Merchant.api_key_hash == digest))).scalar_one_or_none()
    except SQLAlchemyError:
        raise PayApiError(503, "service_unavailable", "merchant lookup unavailable") from None
    if merchant is None or not hmac.compare_digest(merchant.api_key_hash, digest):
        raise PayApiError(401, "invalid_api_key", "invalid API key")
    if not merchant.is_active:
        raise PayApiError(403, "merchant_disabled", "merchant account is disabled")
    if str(merchant.id) != merchant_id.lower():
        raise PayApiError(403, "merchant_id_mismatch", "the API key does not belong to merchant_id")
    return True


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


DisplayState = Literal[
    "ready_to_pay", "payment_detected", "confirmed", "quote_expired", "underpaid", "failed", "refunded"
]


def display_state(session: PaySession, now: datetime | None = None) -> tuple[DisplayState, int]:
    """Plain-language checkout state (Pay v2) and the missing sompi when underpaid."""
    if session.status == "settled":
        return "confirmed", 0
    if session.status == "processing":
        return "payment_detected", 0
    if session.status == "expired":
        return "quote_expired", 0
    if session.status in ("failed", "refunded"):
        # Terminal non-settled stablecoin outcomes: reported explicitly, never mislabelled as an expired quote.
        return session.status, 0
    moment = now or _now()
    if moment >= datetime.fromisoformat(session.expires_at):
        return "quote_expired", 0
    if session.underpaid_amount_sompi > 0:
        return "underpaid", session.underpaid_amount_sompi
    return "ready_to_pay", 0


def _session_response(session: PaySession, status_code: int = 200) -> JSONResponse:
    content = session.model_dump(
        mode="json",
        exclude={"pay_link_id", "underpaid_amount_sompi", "refresh_count", "baseline_txids", "baseline_complete"},
    )
    for optional_key in (
        "covenant_id",
        "token_decimals",
        "amount_token_units",
        "kusdt_settlement",
        *_LOCAL_PRICE_FIELDS,
    ):
        if content.get(optional_key) is None:
            content.pop(optional_key, None)
    state, missing = display_state(session)
    content["display_state"] = state
    content["underpaid_sompi"] = missing
    return JSONResponse(status_code=status_code, content=content, headers=NO_STORE)


def _check_confirmable(session: PaySession, now: datetime) -> None:
    if session.status == "settled":
        raise PayApiError(409, "session_already_settled", "this checkout session is already settled")
    if now >= datetime.fromisoformat(session.expires_at):
        raise PayApiError(410, "session_expired", "this checkout session has expired; create a new one")


def pay_script_url() -> str:
    """auto.js URL on the configured KasGate web origin (KASGATE_PUBLIC_ORIGIN), else https://kasgate.app."""
    origin = (get_settings().kasgate_public_origin or "").strip().rstrip("/")
    if not origin.lower().startswith(("https://", "http://")):
        origin = DEFAULT_WEB_ORIGIN
    return origin + AUTO_JS_PATH


# ---------------------------------------------------------------- endpoints


@router.get("/config")
async def pay_config(
    network: Annotated[str, Depends(get_pay_network)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> JSONResponse:
    try:
        _require_pay_network(network)
        rate, source = await _rate(oracle, allow_fallback=True)
    except PayApiError as exc:
        return exc.response()
    return JSONResponse(
        content={
            "network": network,
            # Sandbox / simulated payments are testnet-10 only: always false on kaspa:mainnet.
            "sandbox_enabled": is_sandbox_network(network),
            "script_url": pay_script_url(),
            "kas_usd_rate": format(rate, "f"),
            "kas_usd_rate_source": source,
            "supported_rails": list(config_rails_for_network(network)),
        }
    )


_LOCAL_PRICE_FIELDS = (
    "fiat_currency",
    "fiat_amount",
    "usd_fiat_rate",
    "filing_currency",
    "kas_filing_rate_at_sale",
    "settlement_currency",
    "settlement_currency_note",
)
STABLECOIN_SETTLEMENT_NOTE = (
    "This rail settles in USD-pegged stablecoins. A price in another currency is converted to USD "
    "at the locked exchange rate, and the stablecoin amount is that USD value."
)
KAS_SETTLEMENT_NOTE = "This rail settles in KAS."


async def _merchant_filing_currency(maker: async_sessionmaker[AsyncSession], merchant_id: str) -> str:
    try:
        merchant_uuid = uuid.UUID(merchant_id)
    except ValueError:
        return "USD"
    try:
        async with maker() as db:
            value = (
                await db.execute(select(Merchant.filing_currency).where(Merchant.id == merchant_uuid))
            ).scalar_one_or_none()
    except SQLAlchemyError:
        return "USD"
    return value or "USD"


async def resolve_local_price(
    request: Request,
    redis: Redis,
    maker: async_sessionmaker[AsyncSession],
    body: CreateSessionRequest,
) -> tuple[Decimal, dict[str, str | None]]:
    """USD amount used for the quote, plus the local-currency snapshot stored on the session."""
    from app.fiat_fx import (
        FILING_CURRENCIES,
        fiat_str,
        fiat_to_usd,
        http_client_of,
        normalize_currency,
        parse_fiat_amount,
        usd_rate_for,
    )

    currency_raw = body.fiat_currency
    if body.fiat_amount is None and currency_raw is None:
        if body.amount_usd is None:
            raise PayApiError(422, "invalid_request", "send amount_usd, or fiat_amount with fiat_currency")
        amount = parse_amount_usd(body.amount_usd, demo=body.demo)
        currency = "USD"
        fiat_amount = amount
        usd_rate = Decimal(1)
    else:
        if currency_raw is None:
            raise PayApiError(422, "invalid_request", "fiat_currency is required with fiat_amount")
        currency = normalize_currency(currency_raw) or ""
        if currency not in FILING_CURRENCIES:
            raise PayApiError(
                422,
                "unsupported_currency",
                "fiat_currency must be one of " + ", ".join(FILING_CURRENCIES),
            )
        if body.fiat_amount is None:
            if currency != "USD" or body.amount_usd is None:
                raise PayApiError(422, "invalid_request", "fiat_amount is required with fiat_currency")
            fiat_amount = parse_amount_usd(body.amount_usd, demo=body.demo)
        else:
            if body.amount_usd is not None:
                raise PayApiError(422, "invalid_request", "send either amount_usd or fiat_amount, not both")
            fiat_amount = parse_fiat_amount(body.fiat_amount, currency)
        usd_rate = await usd_rate_for(redis, http_client_of(request.app.state), currency)
        if currency == "USD":
            amount = parse_amount_usd(format(fiat_amount, "f"), demo=body.demo)
        else:
            amount = fiat_to_usd(fiat_amount, usd_rate)
            low, high = (DEMO_AMOUNT_MIN_USD, DEMO_AMOUNT_MAX_USD) if body.demo else (AMOUNT_MIN_USD, AMOUNT_MAX_USD)
            if not low <= amount <= high:
                kind = "demo " if body.demo else ""
                raise PayApiError(
                    422,
                    "amount_out_of_range",
                    f"{kind}the USD value of this price must be between {low} and {high}",
                )
    filing = await _merchant_filing_currency(maker, body.merchant_id)
    stable = body.settlement_asset.upper() != "KAS"
    snapshot: dict[str, str | None] = {
        "fiat_currency": currency,
        "fiat_amount": fiat_str(fiat_amount, currency),
        "usd_fiat_rate": format(usd_rate, "f"),
        "filing_currency": filing,
        "settlement_currency": "USD" if stable else "KAS",
        "settlement_currency_note": STABLECOIN_SETTLEMENT_NOTE if stable else KAS_SETTLEMENT_NOTE,
    }
    return amount, snapshot


async def filing_rate_snapshot(
    request: Request, redis: Redis, kas_usd_rate: Decimal, filing_currency: str
) -> str | None:
    from app.fiat_fx import filing_rate, http_client_of

    rate = await filing_rate(redis, http_client_of(request.app.state), kas_usd_rate, filing_currency)
    return None if rate is None else format(rate, ".8f")


@router.post("/sessions", status_code=201, dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY))])
async def create_session(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    validator: Annotated[ValidateSettlementAddress, Depends(get_settlement_validator)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    engine: Annotated[Any, Depends(get_pay_engine)],
) -> JSONResponse:
    try:
        _require_pay_network(network)
        link_ctx = LINK_SESSION_CONTEXT.get()
        body_override = None if link_ctx is None else link_ctx.body
        pay_link_id = None if link_ctx is None else link_ctx.pay_link_id
        trusted_merchant = link_ctx is not None and link_ctx.trusted_merchant
        body = body_override if body_override is not None else await _parse_body(request, CreateSessionRequest)
        if body.demo and not is_sandbox_network(network):
            raise PayApiError(403, "sandbox_forbidden", "demo / sandbox checkout is available on kaspa:testnet-10 only")
        amount, local_price = await resolve_local_price(request, redis, maker, body)
        asset, chain = body.settlement_asset.upper(), body.settlement_chain.lower()
        if (asset, chain) in RETIRED_CHECKOUT_RAILS:
            raise PayApiError(422, "unsupported_rail", f"{rail_label(asset, chain)} is no longer offered")
        if is_kusdt_request(asset, chain):
            if network != TESTNET_PAY_NETWORK:
                raise PayApiError(
                    422,
                    "unsupported_rail",
                    "kusdt:kaspa is available on kaspa:testnet-10 only",
                )
            if (asset, chain) != ("KUSDT", "kaspa"):
                raise PayApiError(422, "unsupported_rail", f"{rail_label(asset, chain)} is not a supported rail")
            if body.covenant_id is not None and body.covenant_id.lower() != TN10_KUSDT_COVENANT_ID:
                raise PayApiError(
                    422,
                    "unsupported_rail",
                    "only the Testnet 10 kUSDT covenant_id is supported on kusdt:kaspa",
                )
            if body.demo:
                raise PayApiError(
                    422,
                    "kusdt_sandbox_unsupported",
                    "kusdt:kaspa settles via real Testnet 10 L1 transactions only",
                )
        elif body.covenant_id is not None:
            raise PayApiError(422, "unsupported_rail", "covenant_id is only supported on kusdt:kaspa")
        if (asset, chain) in COMING_SOON_CHECKOUT_RAILS:
            raise PayApiError(
                422,
                "unsupported_rail",
                f"{rail_label(asset, chain)} is coming soon; "
                "use kas:kaspa (Direct KAS), usdc:base, usdt:base, usdt:bnb, or usdt:solana",
            )
        if (
            (asset, chain) not in DIRECT_KAS_RAILS
            and (asset, chain) not in DIRECT_KUSDT_RAILS
            and (asset, chain) not in STABLECOIN_RAILS
        ):
            raise PayApiError(422, "unsupported_rail", f"{rail_label(asset, chain)} is not a supported rail")
        if body.line_items is not None and local_price["fiat_currency"] != "USD":
            raise PayApiError(
                422,
                "line_items_currency_unsupported",
                "line_items are priced in USD; send a USD price when using line_items",
            )
        if body.line_items is not None and line_items_total(body.line_items) != amount:
            raise PayApiError(
                422,
                "line_items_total_mismatch",
                f"line_items add up to {line_items_total(body.line_items)} USD, not amount_usd {amount}",
            )
        authenticated = True if trusted_merchant else await _merchant_authenticated(request, body.merchant_id, maker)
        refund_address = _refund_address(validator, body.customer_refund_address, network)
        try:
            target = validator(asset, chain, body.settlement_address, network=network)
        except PAY_ADDRESSES.settlement_address_error as exc:
            code = getattr(exc, "code", "invalid_settlement_address")
            message = getattr(exc, "message", "settlement_address is not valid for this rail")
            raise PayApiError(422, str(code), str(message)) from None
        settlement_address = _target_str(target, "address", body.settlement_address)
        swap_rail = SWAP_CHECKOUT_RAILS.get((asset, chain))
        if body.buyer_refund_address is not None and (swap_rail is None or body.demo):
            raise PayApiError(
                422,
                "buyer_refund_address_unsupported",
                "buyer_refund_address applies only to a live (non-demo) stablecoin checkout "
                "(usdc:base, usdt:base, usdt:bnb, usdt:solana)",
            )
        if (asset, chain) in STABLECOIN_RAILS and not body.demo:
            if swap_rail is None:
                raise PayApiError(
                    422,
                    "stablecoin_rail_not_live",
                    f"{rail_label(asset, chain)} is a TN10 demo rail only; live stablecoin checkout is non-custodial "
                    "and supports usdc:base (USDC on Base), usdt:base (USDT on Base), usdt:bnb (USDT on BNB), "
                    "and usdt:solana (USDT on Solana)",
                )
            stablecoin_session = await _create_stablecoin_session(
                request,
                redis,
                maker,
                oracle,
                body,
                amount=amount,
                asset=asset,
                chain=chain,
                rail=swap_rail,
                settlement_address=settlement_address,
                customer_refund_address=refund_address,
                authenticated=authenticated,
                network=network,
                pay_link_id=pay_link_id,
                local_price=local_price,
            )
            return _session_response(stablecoin_session, 201)
        if (asset, chain) in (DIRECT_KAS_RAILS | DIRECT_KUSDT_RAILS):
            deposit_address = settlement_address
        else:
            # TN10 demo stablecoin session: it settles only by sandbox_simulate (confirm refuses any txid), so the
            # treasury is a display placeholder here and never receives a deposit.
            deposit_address = get_settings().kasgate_treasury_address
        if not deposit_address.startswith(kaspa_address_prefix(network)):
            raise PayApiError(403, "pay_network_mismatch", f"the deposit address is not a {network} address")
        rate, source = await _rate(oracle, allow_fallback=body.demo)
        local_price["kas_filing_rate_at_sale"] = await filing_rate_snapshot(
            request, redis, rate, str(local_price["filing_currency"])
        )
        base_quote = quote_sompi(amount, rate)
        min_output = get_settings().min_output_sompi
        if base_quote < min_output:
            raise PayApiError(
                422,
                "amount_below_min_output",
                f"amount_usd quotes {base_quote} sompi; a Kaspa payment output must be at least {min_output} sompi",
            )
        created_at_daa = await _current_daa(engine)
        baseline_txids: list[str] = []
        baseline_complete = False
        if (asset, chain) in DIRECT_KAS_RAILS:
            baseline_txids, baseline_max_daa, baseline_complete = await _snapshot_baseline_utxos(
                engine, deposit_address
            )
            if created_at_daa is None and baseline_max_daa is not None:
                created_at_daa = baseline_max_daa
        is_kusdt = (asset, chain) in DIRECT_KUSDT_RAILS
        kusdt_units = usd_to_kusdt_units(amount) if is_kusdt else None
        now = _now()
        session_id = f"pay_{secrets.token_hex(16)}"
        quoted_sompi = await _reserve_quote(redis, deposit_address, base_quote, session_id)
        figures = pay_figures(quoted_sompi, amount, rate)
        session = PaySession(
            session_id=session_id,
            status="pending",
            network=as_pay_network(network),
            merchant_id=body.merchant_id,
            merchant_authenticated=authenticated,
            item_name=body.item_name,
            sku=body.sku,
            origin_url=body.origin_url,
            amount_usd=format(amount, "f"),
            quoted_sompi=quoted_sompi,
            kas_usd_rate=format(rate, "f"),
            kas_usd_rate_source=source,
            settlement_asset=asset,
            settlement_chain=chain,
            settlement_address=settlement_address,
            rail=rail_label(asset, chain),
            deposit_address=deposit_address,
            covenant_id=TN10_KUSDT_COVENANT_ID if is_kusdt else None,
            token_decimals=KUSDT_DECIMALS if is_kusdt else None,
            amount_token_units=kusdt_units,
            demo=body.demo,
            created_at=_iso(now),
            created_at_daa=created_at_daa,
            expires_at=_iso(now + timedelta(seconds=SESSION_TTL_SECONDS)),
            order_id=body.order_id,
            invoice_id=body.invoice_id,
            line_items=body.line_items,
            customer_refund_address=refund_address,
            rate_locked_at=_iso(now),
            rate_expires_at=_iso(now + timedelta(seconds=RATE_LOCK_SECONDS)),
            rate_lock_seconds=RATE_LOCK_SECONDS,
            receipt_id=receipt_id_for(session_id),
            pay_link_id=pay_link_id,
            baseline_txids=baseline_txids,
            baseline_complete=baseline_complete,
            **figures.as_session_fields(),
        )
        session = session.model_copy(update=dict(local_price))
        try:
            stored = await redis.set(
                session_key(session.session_id),
                session.model_dump_json(),
                ex=SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS,
                nx=True,
            )
        except RedisError:
            await _delete_if_held(redis, active_quote_key(deposit_address, quoted_sompi), session_id)
            raise PayApiError(503, "service_unavailable", "session store unavailable") from None
        if not stored:
            await _delete_if_held(redis, active_quote_key(deposit_address, quoted_sompi), session_id)
            raise PayApiError(503, "service_unavailable", "could not allocate a session id; retry")
    except PayApiError as exc:
        return exc.response()
    await persist_order(maker, session)
    return _session_response(session, 201)


def _refund_address(validator: ValidateSettlementAddress, address: str | None, network: str) -> str | None:
    """A Kaspa address of `network` (kaspa: on mainnet, kaspatest: on TN10) or an EIP-55 EVM address; 422 otherwise."""
    if address is None:
        return None
    asset, chain = ("KAS", "kaspa") if address.lower().startswith("kaspa") else ("USDC", "base")
    try:
        target = validator(asset, chain, address, network=network)
    except PAY_ADDRESSES.settlement_address_error as exc:
        message = getattr(exc, "message", "not a valid address")
        raise PayApiError(422, "invalid_customer_refund_address", f"customer_refund_address: {message}") from None
    return _target_str(target, "address", address)


# ---------------------------------------------------------------- non-custodial stablecoin checkout (Wave 4C)


def _swap_failure(exc: SwapError) -> PayApiError:
    return PayApiError(exc.status_code, exc.code, public_swap_message(exc.message))


def _beta_caps() -> StablecoinBetaCaps:
    settings = get_settings()
    return StablecoinBetaCaps(
        max_checkout_usd=format(settings.swap_beta_max_checkout_usd, "f"),
        daily_merchant_cap_usd=format(settings.swap_beta_daily_merchant_cap_usd, "f"),
        daily_global_cap_usd=format(settings.swap_beta_daily_global_cap_usd, "f"),
    )


def stablecoin_checkout_block(out: StablecoinSettlementOut) -> StablecoinCheckout:
    """The session's view of its settlement: the two outputs, the Beta caps and the reconciliation hashes."""
    return StablecoinCheckout(
        settlement_id=str(out.id),
        rail=out.rail,
        provider=out.provider,
        status=out.status,
        merchant_payout_usd=out.merchant_payout_usd,
        merchant_payout_address=out.merchant_payout_address,
        deposit_address=out.swap_deposit_address,
        swap_input_sompi=out.swap_input_sompi,
        treasury_address=out.treasury_address,
        protocol_fee_sompi=out.protocol_fee_sompi,
        total_buyer_sompi=out.total_buyer_sompi,
        outputs=[
            StablecoinCheckoutOutput(
                role="swap_deposit", address=out.swap_deposit_address, amount_sompi=out.swap_input_sompi
            ),
            *(
                [
                    StablecoinCheckoutOutput(
                        role="protocol_fee", address=out.treasury_address, amount_sompi=out.protocol_fee_sompi
                    )
                ]
                if out.protocol_fee_sompi > 0
                else []
            ),
        ],
        buyer_refund_address=out.buyer_refund_address,
        quote_expires_at=_iso(out.quote_expires_at),
        beta_caps=_beta_caps(),
        swap_order_id=out.swap_order_id,
        buyer_kas_txid=out.buyer_kas_txid,
        swap_tx_hash=out.swap_tx_hash,
        merchant_stablecoin_tx_hash=(
            # only once the payout is verified (the settlement FINISHED)
            out.merchant_stablecoin_tx_hash if out.status == "finished" else None
        ),
        error_code=out.error_code,
    )


def apply_stablecoin_settlement(session: PaySession, out: StablecoinSettlementOut) -> PaySession:
    """The session with its settlement's live state. The top-level status follows the settlement lifecycle:

    * no buyer txid bound yet: unchanged (pending);
    * buyer txid bound, settlement in flight (confirming / exchanging / sending, destination check pending):
      "processing" with reconciliation_status "kas_confirmed" (the session is closed to any other payment);
    * settlement FINISHED (payout verified on its destination chain, order settled): "settled" /
      "stablecoin_settled", with the merchant's payout hash and the Receipt v2;
    * settlement failed / refunded / expired: that same status, "needs_reconciliation", never "settled".
    """
    update: dict[str, Any] = {"stablecoin_settlement": stablecoin_checkout_block(out)}
    if out.buyer_kas_txid is not None:
        update.update(
            status="processing",
            settlement_kind="l1",
            txid=out.buyer_kas_txid,
            kas_tx_id=out.buyer_kas_txid,
            reconciliation_status="kas_confirmed",
        )
    if out.status == "finished" and out.settled_at is not None:
        update.update(
            status="settled",
            reconciliation_status="stablecoin_settled",
            settled_at=_iso(out.settled_at),
            settlement_tx_hash=out.merchant_stablecoin_tx_hash,
            settlement_mode=SETTLEMENT_MODE_SANDBOX if out.provider == "mock" else SETTLEMENT_MODE_L1,
            receipt=out.receipt,
        )
    elif out.status in ("failed", "refunded", "expired"):
        update.update(status=out.status, reconciliation_status="needs_reconciliation")
    elif out.buyer_kas_txid is None and out.status == "expired":
        update.update(status="expired")
    return session.model_copy(update=update)


async def _order_pk(maker: async_sessionmaker[AsyncSession], session_id: str) -> uuid.UUID:
    async with maker() as db:
        pk = (await db.execute(select(PayOrder.id).where(PayOrder.session_id == session_id))).scalar_one_or_none()
    if pk is None:
        raise PayApiError(503, "service_unavailable", "the order could not be recorded; retry")
    return pk


async def _drop_unopened_order(maker: async_sessionmaker[AsyncSession], order_pk: uuid.UUID) -> None:
    """The settlement could not be opened: remove the still-pending order row it would have settled (it has no
    settlement, no payment and no events), so the merchant's books never show a checkout that never existed."""
    try:
        async with maker.begin() as db:
            await db.execute(
                delete(PayOrder).where(
                    PayOrder.id == order_pk,
                    PayOrder.status == "pending",
                    ~exists().where(StablecoinSettlement.pay_order_id == order_pk),
                )
            )
    except SQLAlchemyError:
        logger.warning("could not drop the unopened stablecoin order %s", order_pk, exc_info=True)


async def _finalize_order(
    maker: async_sessionmaker[AsyncSession], order_pk: uuid.UUID, row: StablecoinSettlement, rate: Decimal
) -> tuple[Decimal, Decimal]:
    """The order's figures become the 2-output split (gross = X + F, platform fee = F, net = X; the merchant receives
    the exact invoice in stablecoin). Returns (platform fee USD, net USD)."""
    fee_usd = usd_of_sompi(row.protocol_fee_sompi, rate)
    net_usd = Decimal(row.merchant_payout_usd).quantize(Decimal("0.01"))
    async with maker.begin() as db:
        await db.execute(
            update(PayOrder)
            .where(PayOrder.id == order_pk, PayOrder.status == "pending")
            .values(
                deposit_address=row.swap_deposit_address,
                gross_sompi=row.total_buyer_sompi,
                platform_fee_sompi=row.protocol_fee_sompi,
                platform_fee_usd=fee_usd,
                net_settlement_sompi=row.swap_input_sompi,
                net_settlement_usd=net_usd,
                rate_expires_at=row.quote_expires_at,
            )
        )
    return fee_usd, net_usd


async def _create_stablecoin_session(
    request: Request,
    redis: Redis,
    maker: async_sessionmaker[AsyncSession],
    oracle: RateProvider,
    body: CreateSessionRequest,
    *,
    amount: Decimal,
    asset: str,
    chain: str,
    rail: StablecoinRail,
    settlement_address: str,
    customer_refund_address: str | None,
    authenticated: bool,
    network: str,
    pay_link_id: str | None = None,
    local_price: dict[str, str | None] | None = None,
) -> PaySession:
    """A live stablecoin session: Beta caps + the provider's fixed-rate order + the settlement (app.pay_routes), and
    the buyer's 2-output payment instructions. KasGate never receives a deposit."""
    settings = get_settings()
    if not settings.swap_active:
        raise PayApiError(404, "stablecoin_settlement_disabled", "stablecoin settlement is not enabled")
    if not authenticated:
        raise PayApiError(
            401,
            "merchant_auth_required",
            "a live stablecoin checkout opens a swap order on the merchant's books: send the merchant API key "
            "(Authorization: Bearer kg_...)",
        )
    if body.buyer_refund_address is None:
        raise PayApiError(
            422,
            "buyer_refund_address_required",
            "a stablecoin checkout needs buyer_refund_address: the buyer's own Kaspa address the swap provider "
            "refunds to (never the KasGate treasury)",
        )
    route = resolve_swap_router(request.app.state)
    try:
        parsed, payout, refund = route.validate_inputs(rail.value, settlement_address, body.buyer_refund_address)
        check_single_checkout(settings, amount)
    except SwapError as exc:
        raise _swap_failure(exc) from None
    if local_price is None:
        local_price = {}
    rate, source = await _rate(oracle, allow_fallback=False)
    if "filing_currency" in local_price:
        local_price["kas_filing_rate_at_sale"] = await filing_rate_snapshot(
            request, redis, rate, str(local_price["filing_currency"])
        )
    base_quote = quote_sompi(amount, rate)
    now = _now()
    session_id = f"pay_{secrets.token_hex(16)}"
    provisional = PaySession(
        session_id=session_id,
        status="pending",
        network=as_pay_network(network),
        merchant_id=body.merchant_id,
        merchant_authenticated=True,
        item_name=body.item_name,
        sku=body.sku,
        origin_url=body.origin_url,
        amount_usd=format(amount, "f"),
        quoted_sompi=max(base_quote, 1),
        kas_usd_rate=format(rate, "f"),
        kas_usd_rate_source=source,
        settlement_asset=asset,
        settlement_chain=chain,
        settlement_address=payout,
        rail=rail_label(asset, chain),
        # Placeholder until the provider's order exists (replaced below, before the session is ever returned).
        deposit_address=settings.kasgate_treasury_address,
        demo=False,
        created_at=_iso(now),
        created_at_daa=None,
        expires_at=_iso(now + timedelta(seconds=SESSION_TTL_SECONDS)),
        order_id=body.order_id,
        invoice_id=body.invoice_id,
        line_items=body.line_items,
        customer_refund_address=customer_refund_address,
        rate_locked_at=_iso(now),
        rate_expires_at=_iso(now + timedelta(seconds=RATE_LOCK_SECONDS)),
        rate_lock_seconds=RATE_LOCK_SECONDS,
        receipt_id=receipt_id_for(session_id),
        pay_link_id=pay_link_id,
        **pay_figures(max(base_quote, 1), amount, rate).as_session_fields(),
    )
    provisional = provisional.model_copy(update=dict(local_price))
    try:
        recorded = await persist_order(maker, provisional, strict=True)
    except OrderPersistenceError:
        raise PayApiError(503, "service_unavailable", "the order could not be recorded; retry") from None
    if not recorded:
        raise PayApiError(404, "merchant_not_found", "merchant_id is not a registered merchant")
    order_pk = await _order_pk(maker, session_id)
    try:
        row = await open_stablecoin_settlement(
            route,
            maker,
            settings,
            merchant_id=uuid.UUID(body.merchant_id),
            pay_order_id=order_pk,
            amount_usd=amount,
            rail=parsed,
            payout_address=payout,
            refund_address=refund,
        )
    except SwapError as exc:
        await _drop_unopened_order(maker, order_pk)
        raise _swap_failure(exc) from None
    except Exception:
        await _drop_unopened_order(maker, order_pk)
        logger.exception("could not open the stablecoin settlement of %s", session_id)
        raise PayApiError(503, "service_unavailable", "the stablecoin checkout could not be opened; retry") from None
    try:
        fee_usd, net_usd = await _finalize_order(maker, order_pk, row, rate)
        expires = min(now + timedelta(seconds=SESSION_TTL_SECONDS), row.quote_expires_at)
        session = provisional.model_copy(
            update={
                "quoted_sompi": row.total_buyer_sompi,
                "deposit_address": row.swap_deposit_address,
                "expires_at": _iso(expires),
                "rate_expires_at": _iso(row.quote_expires_at),
                "platform_fee_sompi": row.protocol_fee_sompi,
                "platform_fee_kas": kas_str(row.protocol_fee_sompi),
                "platform_fee_usd": usd_str(fee_usd),
                "net_settlement_sompi": row.swap_input_sompi,
                "net_settlement_kas": kas_str(row.swap_input_sompi),
                "net_settlement_usd": usd_str(net_usd),
                "stablecoin_settlement": stablecoin_checkout_block(settlement_out(row, session_id)),
            }
        )
        stored = await redis.set(
            session_key(session_id),
            session.model_dump_json(),
            ex=SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS,
            nx=True,
        )
        if not stored:
            raise RedisError("session id collision")
    except (RedisError, SQLAlchemyError):
        # The buyer never saw this session: close its settlement so it cannot be paid and releases its cap volume.
        await expire_unpaid_settlement(maker, row.id)
        raise PayApiError(503, "service_unavailable", "session store unavailable; retry") from None
    return session


async def _overlay_stablecoin(maker: async_sessionmaker[AsyncSession], session: PaySession) -> PaySession:
    """Best effort, read-only: the stored session with its settlement's current state from the database."""
    block = session.stablecoin_settlement
    if block is None:
        return session
    try:
        async with maker() as db:
            row = (
                await db.execute(
                    select(StablecoinSettlement)
                    .join(PayOrder, PayOrder.id == StablecoinSettlement.pay_order_id)
                    .where(
                        StablecoinSettlement.id == uuid.UUID(block.settlement_id),
                        PayOrder.session_id == session.session_id,
                    )
                )
            ).scalar_one_or_none()
    except (SQLAlchemyError, OSError, ValueError):
        logger.warning("could not read the stablecoin settlement of %s", session.session_id, exc_info=True)
        return session
    return session if row is None else apply_stablecoin_settlement(session, settlement_out(row, session.session_id))


async def _confirm_stablecoin(
    request: Request, redis: Redis, maker: async_sessionmaker[AsyncSession], session: PaySession, txid: str
) -> PaySession:
    """Bind the buyer's 2-output txid to the session's settlement (app.pay_routes.bind_stablecoin_payment: the txid is
    locked BEFORE it is verified, both outputs are verified exactly, the direct-KAS path is closed), sync it once and
    store the session's new state. A repeated confirm of an already-bound session returns the stored state."""
    block = session.stablecoin_settlement
    if block is None:
        raise _not_found()
    try:
        async with maker() as db:
            merchant = await db.get(Merchant, uuid.UUID(session.merchant_id))
    except (SQLAlchemyError, OSError):
        raise PayApiError(503, "service_unavailable", "merchant lookup unavailable") from None
    if merchant is None or not merchant.is_active:
        raise PayApiError(403, "merchant_disabled", "the merchant of this checkout is not active")
    state = request.app.state
    settlement_id = uuid.UUID(block.settlement_id)
    try:
        # Already bound: answer with the stored state instead of polling the provider and the destination chain again.
        out = await bound_stablecoin_payment(maker, merchant, settlement_id)
        if out is None:
            out = await bind_stablecoin_payment(
                resolve_swap_router(state),
                resolve_buyer_verifier(state),
                resolve_destination_verifier(state),
                maker,
                redis,
                merchant,
                uuid.UUID(block.settlement_id),
                txid,
                get_settings(),
            )
    except StablecoinApiError as exc:
        raise PayApiError(exc.status_code, exc.code, exc.message) from None
    except SwapError as exc:
        raise _swap_failure(exc) from None
    try:
        current = await _load_session(redis, session.session_id)
    except PayApiError:
        current = session
    updated = apply_stablecoin_settlement(current, out)
    key = session_key(session.session_id)
    ttl = await redis.ttl(key)
    await redis.set(key, updated.model_dump_json(), ex=ttl if ttl and ttl > 0 else SETTLED_RETENTION_SECONDS)
    return updated


async def _maybe_auto_confirm_kas_session(
    redis: Redis,
    session: PaySession,
    *,
    network: str,
    verifier: VerifyPayL1Settlement,
    routers: tuple[PayoutRouter, ...],
    engine: Any,
    maker: async_sessionmaker[AsyncSession],
    payer_lookup: PayerLookup | None = None,
) -> PaySession:
    """Detect and settle an incoming direct KAS payment on-chain during session polling (fail-open, rate-limited)."""
    if (
        session.status != "pending"
        or session.rail != "kas:kaspa"
        or session.network != network
        or not session.settlement_address
        or not session.deposit_address
        or (session.demo and session.kas_usd_rate_source != "oracle")
        or _now() >= datetime.fromisoformat(session.expires_at)
    ):
        return session
    lookup = getattr(engine, "utxos_for_address", None)
    if lookup is None:
        return session
    created_daa = session.created_at_daa
    # Without a complete baseline, only a strictly newer block DAA score proves the payment came after creation.
    # With neither a complete baseline nor a valid DAA floor, never auto-confirm (fail closed).
    if not session.baseline_complete and (created_daa is None or created_daa <= 0):
        return session
    try:
        acquired = await redis.set(
            session_scan_key(session.session_id),
            "1",
            nx=True,
            ex=SESSION_SCAN_COOLDOWN_SECONDS,
        )
    except RedisError:
        logger.warning("direct KAS auto-confirm cooldown check failed for %s", session.session_id)
        return session
    if not acquired:
        return session
    try:
        async with asyncio.timeout(AUTO_CONFIRM_SCAN_TIMEOUT_SECONDS):
            entries = await lookup(session.deposit_address)
    except Exception:
        logger.warning("direct KAS auto-confirm UTXO scan failed for %s", session.session_id, exc_info=True)
        return session
    if not isinstance(entries, list) or not entries:
        return session

    totals: dict[str, int] = {}
    min_daas: dict[str, int] = {}
    seen_outpoints: set[tuple[str, int]] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        outpoint = entry.get("outpoint")
        utxo = entry.get("utxoEntry")
        if not isinstance(outpoint, dict) or not isinstance(utxo, dict):
            continue
        raw_txid = outpoint.get("transactionId")
        if not isinstance(raw_txid, str):
            continue
        txid = raw_txid.lower()
        if not _TXID_RE.fullmatch(txid):
            continue
        raw_idx = outpoint.get("index")
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 0:
            outpoint_key = (txid, raw_idx)
            if outpoint_key in seen_outpoints:
                continue
            seen_outpoints.add(outpoint_key)
        amount = _entry_int(utxo.get("amount"))
        if amount is None or amount <= 0:
            continue
        totals[txid] = totals.get(txid, 0) + amount
        daa = _entry_int(utxo.get("blockDaaScore"))
        if daa is not None and daa >= 0:
            prev = min_daas.get(txid)
            if prev is None or daa < prev:
                min_daas[txid] = daa

    baseline = {t.lower() for t in session.baseline_txids}
    candidates: list[tuple[str, int, int | None]] = []
    for txid, paid_sompi in totals.items():
        if paid_sompi < session.quoted_sompi:
            continue
        if txid in baseline:
            continue
        daa = min_daas.get(txid)
        if not session.baseline_complete:
            if daa is None or created_daa is None or daa <= created_daa:
                continue
        elif created_daa is not None and created_daa > 0 and daa is not None and 0 < daa < created_daa:
            continue
        candidates.append((txid, paid_sompi, daa))
    if not candidates:
        return session

    candidates.sort(
        key=lambda item: (
            0 if item[1] == session.quoted_sompi else 1,
            item[1],
            item[2] if item[2] is not None else 2**63 - 1,
            item[0],
        )
    )

    for txid, _paid_sompi, _daa in candidates:
        try:
            claimed = bool(
                await redis.exists(txid_lock_key(txid))
                or await redis.exists(receipt_redis_key(txid))
                or await redis.exists(shared_tx_lock_key(txid))
            )
        except RedisError:
            logger.warning("direct KAS auto-confirm claim check failed for %s", session.session_id)
            return session
        if claimed:
            continue
        try:
            return await _confirm_locked(
                redis,
                session.session_id,
                txid,
                network,
                verifier,
                routers,
                engine,
                maker,
                payer_lookup,
            )
        except PayApiError as exc:
            if exc.code in ("confirm_in_progress", "session_already_settled"):
                try:
                    return await _load_session(redis, session.session_id)
                except (PayApiError, RedisError):
                    return session
            if exc.code in (
                "txid_already_used",
                "l1_amount_mismatch",
                "l1_tx_predates_session",
                "l1_payment_not_found",
                "l1_underpaid",
                "l1_daa_score_missing",
            ):
                continue
            logger.warning(
                "direct KAS auto-confirm skipped for %s (txid=%s): %s",
                session.session_id,
                txid,
                exc.code,
            )
            return session
        except RedisError:
            logger.warning("direct KAS auto-confirm hit Redis error for %s", session.session_id)
            return session
        except Exception:
            logger.warning("direct KAS auto-confirm unexpected error for %s", session.session_id, exc_info=True)
            return session

    try:
        return await _load_session(redis, session.session_id)
    except (PayApiError, RedisError):
        return session


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    verifier: Annotated[VerifyPayL1Settlement, Depends(get_l1_verifier)],
    routers: Annotated[tuple[PayoutRouter, ...], Depends(get_payout_routers)],
    engine: Annotated[Any, Depends(get_pay_engine)],
    payer_lookup: Annotated[PayerLookup | None, Depends(get_payer_lookup)],
) -> JSONResponse:
    try:
        _require_pay_network(network)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        session = await _overlay_stablecoin(maker, await _load_session(redis, session_id))
    except PayApiError as exc:
        return exc.response()
    session = await _maybe_auto_confirm_kas_session(
        redis,
        session,
        network=network,
        verifier=verifier,
        routers=routers,
        engine=engine,
        maker=maker,
        payer_lookup=payer_lookup,
    )
    await _maybe_emit_expired(maker, session)
    return _session_response(session)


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
    """Only when the txid did NOT verify: drop the txid locks this session holds, so a corrected retry can use it."""
    await _delete_if_held(redis, txid_lock_key(claim.txid), claim.session_id)
    await _delete_if_held(redis, shared_tx_lock_key(claim.txid), claim.shared_value)


async def _persist_txid(redis: Redis, claim: _TxidClaim) -> None:
    """Verification passed: the txid locks never expire and are never deleted."""
    await redis.set(txid_lock_key(claim.txid), claim.session_id)
    await redis.set(shared_tx_lock_key(claim.txid), claim.shared_value)


async def txid_in_ledger(maker: async_sessionmaker[AsyncSession], txid: str) -> bool:
    """Is txid already a gateway settlement, prepaid deposit, or settled Pay order?"""
    async with maker() as db:
        for column in (Settlement.tx_id, PrepaidDeposit.tx_id, PayOrder.kas_tx_id):
            if (await db.execute(select(column).where(column == txid).limit(1))).first() is not None:
                return True
    return False


async def _check_ledger(redis: Redis, claim: _TxidClaim, maker: async_sessionmaker[AsyncSession]) -> None:
    try:
        used = await txid_in_ledger(maker, claim.txid)
    except (SQLAlchemyError, OSError):
        logger.warning("ledger lookup for %s failed", claim.txid, exc_info=True)
        await _release_txid(redis, claim)
        raise PayApiError(503, "service_unavailable", "the payment ledger is unavailable; retry") from None
    if used:
        await _release_txid(redis, claim)
        raise PayApiError(409, "txid_already_used", "this txid has already been used for another payment")


_UNAVAILABLE_REASONS: Final = frozenset({"rpc_unavailable", "engine_error"})
_NOT_FOUND_REASONS: Final = frozenset({"tx_not_found", "wrong_recipient"})
_NETWORK_REASONS: Final = frozenset(
    {"network_mismatch", "pay_testnet_only", "pay_network_unsupported", "unsupported_network"}
)


def _reason_failure(reason: str) -> PayApiError:
    if reason in _UNAVAILABLE_REASONS or reason.endswith(("_unavailable", "_error")):
        return PayApiError(503, "rpc_unavailable", f"the payment could not be verified right now ({reason}); retry")
    if reason in _NOT_FOUND_REASONS:
        return PayApiError(
            402, "l1_payment_not_found", "no accepted output of this txid pays the deposit address (" + reason + ")"
        )
    if reason == "underpaid":
        return PayApiError(402, "l1_underpaid", "the payment is below the quoted amount")
    if reason in _NETWORK_REASONS:
        return PayApiError(403, "pay_network_mismatch", "the payment could not be verified on this gateway's network")
    return PayApiError(402, "l1_verification_failed", f"the payment could not be verified ({reason[:64]})")


def _l1_failure(exc: Exception) -> PayApiError:
    raw_code = getattr(exc, "code", None)
    return _reason_failure(raw_code if isinstance(raw_code, str) and raw_code else "l1_verification_failed")


def _int_field(result: object, *names: str) -> int | None:
    for name in names:
        value = getattr(result, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def check_verification(result: object, *, txid: str, session: PaySession) -> None:
    """Fail closed on the verifier's result: "verified" first, then address, acceptance, EXACT amount, age."""
    verified = getattr(result, "verified", None)
    if not isinstance(verified, bool):
        raise PayApiError(402, "l1_verification_failed", "unexpected verification result")
    if not verified:
        reason = getattr(result, "reason", None)
        raise _reason_failure(reason if isinstance(reason, str) and reason else "l1_verification_failed")
    for name in ("txid", "tx_id"):
        value = getattr(result, name, None)
        if value is not None and (not isinstance(value, str) or value.lower() != txid):
            raise PayApiError(402, "l1_txid_mismatch", "verification returned a different txid")
    expected = getattr(result, "expected_address", None)
    if expected is not None and expected != session.deposit_address:
        raise PayApiError(402, "l1_payment_not_found", "verification checked a different address")
    accepted = getattr(result, "confirmations_or_accepted", None)
    if accepted is not None and (
        isinstance(accepted, bool) and not accepted or isinstance(accepted, int) and accepted < 1
    ):
        raise PayApiError(402, "l1_payment_not_found", "the payment is not accepted on L1 yet")
    paid = _int_field(result, "paid_sompi", "amount_sompi")
    if paid is None:
        raise PayApiError(402, "l1_verification_failed", "verification did not report the paid amount")
    if paid < session.quoted_sompi:
        raise PayApiError(402, "l1_underpaid", "the payment is below the quoted amount")
    if paid != session.quoted_sompi:
        raise PayApiError(
            402, "l1_amount_mismatch", f"the payment must be exactly {session.quoted_sompi} sompi for this session"
        )
    block_daa = _int_field(result, "min_block_daa_score", "block_daa_score")
    # Fail closed: without both DAA scores the payment's age cannot be proven, so it cannot settle.
    if session.created_at_daa is None:
        raise PayApiError(503, "rpc_unavailable", "the session has no creation DAA score, so payment age is unknown")
    if block_daa is None:
        raise PayApiError(
            402, "l1_daa_score_missing", "verification did not report the payment's block DAA score; age unknown"
        )
    if block_daa < session.created_at_daa:
        raise PayApiError(402, "l1_tx_predates_session", "this payment was accepted before the session was created")


async def _verify_l1(
    redis: Redis, claim: _TxidClaim, session: PaySession, verifier: VerifyPayL1Settlement, engine: Any
) -> None:
    try:
        async with asyncio.timeout(VERIFY_TIMEOUT_SECONDS):
            outcome = verifier(
                claim.txid,
                expected_address=session.deposit_address,
                min_amount_sompi=session.quoted_sompi,
                kaspa_engine=engine,
                expected_network=session.network,
            )
            result = await outcome if inspect.isawaitable(outcome) else outcome
        try:
            check_verification(result, txid=claim.txid, session=session)
        except PayApiError as exc:
            if exc.code == "l1_underpaid":
                await _record_underpaid(redis, session, _int_field(result, "paid_sompi", "amount_sompi"))
            raise
    except PayApiError:
        await _release_txid(redis, claim)
        raise
    except TimeoutError:
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "L1 verification timed out; retry") from None
    except (PaymentVerificationError, PAY_ADDRESSES.settlement_address_error) as exc:
        await _release_txid(redis, claim)
        raise _l1_failure(exc) from None
    except Exception:
        logger.exception("L1 verification of %s for %s failed unexpectedly", claim.txid, session.session_id)
        await _release_txid(redis, claim)
        raise PayApiError(503, "rpc_unavailable", "the payment could not be verified right now; retry") from None


async def _record_underpaid(redis: Redis, session: PaySession, paid_sompi: int | None) -> None:
    """Best effort: remember how many sompi an underpaid L1 payment is short, for display_state "underpaid"."""
    if paid_sompi is None or paid_sompi <= 0 or paid_sompi >= session.quoted_sompi:
        return
    missing = session.quoted_sompi - paid_sompi
    if missing == session.underpaid_amount_sompi:
        return
    try:
        key = session_key(session.session_id)
        ttl = await redis.ttl(key)
        current = await _load_session(redis, session.session_id)
        if current.status != "pending":
            return
        updated = current.model_copy(update={"underpaid_amount_sompi": missing})
        await redis.set(key, updated.model_dump_json(), ex=ttl if ttl and ttl > 0 else EXPIRED_RETENTION_SECONDS)
    except (RedisError, PayApiError):
        logger.warning("could not record the underpaid amount of %s", session.session_id)


def receipt_request_sha256(session: PaySession) -> str:
    """Commits the receipt to the exact quote: who, auth state, address, price, rate, demo flag and item."""
    quote = {
        "amount_usd": session.amount_usd,
        "demo": session.demo,
        "deposit_address": session.deposit_address,
        "item_name": session.item_name,
        "kas_usd_rate": session.kas_usd_rate,
        "kas_usd_rate_source": session.kas_usd_rate_source,
        "merchant_authenticated": session.merchant_authenticated,
        "merchant_id": session.merchant_id,
        "network": session.network,
        "origin_url": session.origin_url,
        "quoted_sompi": session.quoted_sompi,
        "session_id": session.session_id,
        "settlement_address": session.settlement_address,
        "settlement_asset": session.settlement_asset,
        "settlement_chain": session.settlement_chain,
        "sku": session.sku,
    }
    # Wave 3: order matching, itemized lines and the locked price are committed too, only when present, so receipts
    # of sessions created before this release keep their exact request_sha256.
    extra: dict[str, Any] = {
        "customer_refund_address": session.customer_refund_address,
        "invoice_id": session.invoice_id,
        "line_items": None
        if session.line_items is None
        else [item.model_dump(mode="json") for item in session.line_items],
        "net_settlement_sompi": session.net_settlement_sompi,
        "order_id": session.order_id,
        "platform_fee_sompi": session.platform_fee_sompi,
        "rate_expires_at": session.rate_expires_at,
        "rate_locked_at": session.rate_locked_at,
        "receipt_id": session.receipt_id,
    }
    quote.update({name: value for name, value in extra.items() if value is not None})
    return hashlib.sha256(canonical_json(quote).encode("utf-8")).hexdigest()


def receipt_endpoint_slug(session: PaySession) -> str:
    if session.demo:
        return f"pay-sandbox/{session.merchant_id}"
    if session.merchant_authenticated:
        return f"pay/{session.merchant_id}"
    return f"pay-unverified/{session.merchant_id}"


def sandbox_signing_secret(production_secret: bytes) -> bytes:
    """Domain-separated sandbox key: sha256("kasgate-pay-sandbox-key:" || production secret)."""
    return hashlib.sha256(SANDBOX_KEY_DOMAIN + production_secret).digest()


def sandbox_receipt_digest(fields: dict[str, Any]) -> bytes:
    return tagged_hash(SANDBOX_RECEIPT_TAG, canonical_json(fields).encode("utf-8"))


def sign_sandbox_receipt(
    production_secret: bytes,
    *,
    endpoint_slug: str,
    request_sha256: str,
    response_sha256: str,
    reference: str,
    settled_at: str,
) -> dict[str, Any]:
    secret = sandbox_signing_secret(production_secret)
    fields: dict[str, Any] = {
        "endpoint_slug": endpoint_slug,
        "key_id": public_key_from_secret(secret).hex(),
        "payment_kind": "sandbox",
        "request_sha256": request_sha256,
        "response_sha256": response_sha256,
        "response_status": 200,
        "scheme": RECEIPT_SCHEME,
        "settled_at": settled_at,
        "txid": reference,
    }
    signature = sign_schnorr(sandbox_receipt_digest(fields), secret, secrets.token_bytes(32))
    return {**fields, "gateway_signature": signature.hex()}


def sandbox_ref(session_id: str) -> str:
    """Receipt and payout id of a TN10 demo simulation (domain-separated hash; never a real txid)."""
    return hashlib.sha256(f"{SANDBOX_REF_TAG}\n{session_id}".encode()).hexdigest()


def _kusdt_verification_failure(proof: KusdtTransferProof) -> PayApiError:
    reason = proof.failure_reason or "verification_failed"
    if reason in {"unsupported_network", "mainnet_covenant_rejected", "invalid_covenant_id"}:
        return PayApiError(422, "unsupported_rail", f"kUSDT L1 verification rejected ({reason})")
    if reason in {"rpc_unavailable", "network_check_failed"} or reason.endswith(("_unavailable", "_error")):
        return PayApiError(503, "rpc_unavailable", f"kUSDT payment could not be verified right now ({reason}); retry")
    if reason in {"unconfirmed", "insufficient_daa_depth"}:
        return PayApiError(402, "l1_unconfirmed", f"kUSDT transaction has not reached required finality ({reason})")
    if reason == "insufficient_amount":
        return PayApiError(
            402,
            "l1_underpaid",
            f"kUSDT transaction paid {proof.matched_amount_units} units, below required {proof.expected_amount_units}",
        )
    return PayApiError(402, "l1_payment_not_found", f"kUSDT L1 settlement verification failed ({reason})")


async def _claim_kusdt_output(redis: Redis, txid: str, output_index: int, session_id: str) -> None:
    key = kusdt_output_lock_key(txid, output_index)
    if not await redis.set(key, session_id, nx=True, ex=REPLAY_LOCK_TTL_SECONDS) and (
        _text(await redis.get(key)) != session_id
    ):
        raise PayApiError(409, "txid_already_used", "this kUSDT output has already been used for another payment")


async def _persist_kusdt_output(redis: Redis, txid: str, output_index: int, session_id: str) -> None:
    await redis.set(kusdt_output_lock_key(txid, output_index), session_id)


async def _issue_receipt(
    redis: Redis,
    session: PaySession,
    payout: PayoutRecord,
    reference: str,
    settled_at: str,
    *,
    kusdt_settlement: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    request_sha256 = receipt_request_sha256(session)
    response_sha256 = hashlib.sha256(canonical_json(payout.model_dump(mode="json")).encode("utf-8")).hexdigest()
    settings = get_settings()
    if session.demo:
        secret = signing_secret(settings)
        if secret is None:
            return None
        # Sandbox receipts are returned only with the session: never stored for GET /v1/receipts/{id}.
        return await asyncio.to_thread(
            sign_sandbox_receipt,
            secret,
            endpoint_slug=receipt_endpoint_slug(session),
            request_sha256=request_sha256,
            response_sha256=response_sha256,
            reference=reference,
            settled_at=settled_at,
        )
    kusdt_block = KusdtSettlementBlock.model_validate(kusdt_settlement) if kusdt_settlement is not None else None
    receipt = await asyncio.to_thread(
        sign_receipt,
        settings,
        endpoint_slug=receipt_endpoint_slug(session),
        request_sha256=request_sha256,
        response_sha256=response_sha256,
        response_status=200,
        txid=reference,
        settled_at=settled_at,
        version=2 if kusdt_block is not None else None,
        kusdt_settlement=kusdt_block,
    )
    if receipt is not None:
        await store_receipt(redis, receipt)
    return receipt


def _link_completed() -> PayApiError:
    return PayApiError(
        409,
        "pay_link_completed",
        "this single-use payment link was already paid by another checkout session; this payment was not settled",
    )


async def _settle(
    redis: Redis,
    session: PaySession,
    *,
    network: str,
    txid: str | None,
    routers: tuple[PayoutRouter, ...],
    now: datetime,
    maker: async_sessionmaker[AsyncSession] | None = None,
    payer_address: str | None = None,
    kusdt_proof: KusdtTransferProof | None = None,
) -> PaySession:
    reference = txid if txid is not None else sandbox_ref(session.session_id)
    kusdt_block = kusdt_proof.to_receipt_settlement_block() if kusdt_proof is not None else None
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
        amount_token_units=(
            kusdt_proof.matched_amount_units if kusdt_proof is not None else session.amount_token_units
        ),
        covenant_id=kusdt_proof.covenant_id if kusdt_proof is not None else session.covenant_id,
        token_decimals=kusdt_proof.decimals if kusdt_proof is not None else session.token_decimals,
    )
    try:
        payout = await select_router(session.settlement_asset, session.settlement_chain, routers).execute(evidence)
    except PayoutNetworkError as exc:
        raise PayApiError(403, exc.code, exc.message) from None
    except PayoutError as exc:
        raise PayApiError(502, exc.code, exc.message) from None
    settled_at = _iso(now)
    receipt = await _issue_receipt(redis, session, payout, reference, settled_at, kusdt_settlement=kusdt_block)
    direct_l1_rail = (session.settlement_asset, session.settlement_chain) in (DIRECT_KAS_RAILS | DIRECT_KUSDT_RAILS)
    kas_rail = direct_l1_rail
    settled = session.model_copy(
        update={
            "status": "settled",
            "settled_at": settled_at,
            "settlement_kind": "l1" if txid is not None else "sandbox_simulated",
            "txid": txid,
            "payout": payout,
            "receipt": receipt,
            "kusdt_settlement": kusdt_block,
            "reconciliation_status": "reconciled",
            "kas_tx_id": txid,
            "settlement_tx_hash": txid if txid is not None and direct_l1_rail else payout.payout_tx_ref,
            "settlement_mode": SETTLEMENT_MODE_L1 if txid is not None and direct_l1_rail else SETTLEMENT_MODE_SANDBOX,
            "payer_address": payer_address,
            "receipt_id": session.receipt_id or receipt_id_for(session.session_id),
        }
    )
    settled = settled.model_copy(update={"itemized_receipt": await _itemized_receipt(settled, settled_at)})
    link_claimed = False
    if maker is not None and settled.pay_link_id is not None:
        # Fail closed before anything is recorded: refuse a second settlement of a single-use link, and refuse to
        # settle at all when the link state cannot be read.
        try:
            taken = await single_use_link_completed_by_other(maker, settled.pay_link_id, settled.session_id)
        except Exception:
            await _abandon_settlement(redis, session, txid)
            raise PayApiError(503, "service_unavailable", "the payment link could not be checked; retry") from None
        if taken:
            await _abandon_settlement(redis, session, txid)
            raise _link_completed()
    if maker is not None:
        events = [EVENT_KAS_CONFIRMED] if txid is not None or kas_rail else []
        if not kas_rail:
            events.append(EVENT_STABLECOIN_SETTLED)
        events.append(EVENT_RECONCILED)
        # Postgres FIRST: Redis must never say "settled" for an order (and webhooks) that was not durably recorded.
        try:
            recorded = await persist_order(maker, settled, events, strict=True)
        except PayLinkAlreadyCompletedError:
            await _abandon_settlement(redis, session, txid)
            raise _link_completed() from None
        except OrderPersistenceError:
            await _abandon_settlement(redis, session, txid)
            raise PayApiError(
                503, "service_unavailable", "the settlement could not be recorded; retry the confirmation"
            ) from None
        else:
            link_claimed = recorded
    if maker is not None and settled.pay_link_id is not None and not link_claimed:
        # The order row was not persisted: claim the single-use link here, before Redis says "settled".
        try:
            claimed = await complete_link_for_session(maker, settled.pay_link_id, settled.session_id)
        except Exception:
            await _abandon_settlement(redis, session, txid)
            raise PayApiError(503, "service_unavailable", "the payment link could not be completed; retry") from None
        if not claimed:
            await _abandon_settlement(redis, session, txid)
            raise _link_completed()
    await redis.set(session_key(session.session_id), settled.model_dump_json(), ex=SETTLED_RETENTION_SECONDS)
    return settled


async def _abandon_settlement(redis: Redis, session: PaySession, txid: str | None) -> None:
    """Settlement did not complete: drop the receipt stored for this txid and the txid locks this session holds, so the
    buyer's retry re-verifies and settles cleanly (the txid is still locked BEFORE every verification)."""
    if txid is None:
        return
    try:
        await redis.delete(receipt_redis_key(txid))
    except RedisError:
        logger.warning("could not drop the unsettled receipt of %s", txid)
    await _release_txid(redis, _TxidClaim(txid=txid, session_id=session.session_id))


async def _itemized_receipt(session: PaySession, issued_at: str) -> dict[str, Any] | None:
    """The signed itemized receipt (sandbox key for demo sessions); None when no receipt key is configured."""
    secret = signing_secret(get_settings())
    if secret is None:
        return None
    if session.demo:
        secret = sandbox_signing_secret(secret)
    fields = itemized_receipt_fields(session, issued_at_utc=issued_at, secret=secret)
    return await asyncio.to_thread(sign_itemized_receipt, secret, fields, secrets.token_bytes(32))


async def _payer_address(lookup: PayerLookup | None, txid: str) -> str | None:
    """Best effort, never breaking verification: the verified tx's first input's previous-outpoint address."""
    if lookup is None:
        return None
    try:
        async with asyncio.timeout(PAYER_LOOKUP_TIMEOUT_SECONDS):
            return await lookup(txid)
    except Exception:
        logger.warning("payer address lookup for %s failed", txid, exc_info=True)
        return None


async def _confirm_locked(
    redis: Redis,
    session_id: str,
    txid: str | None,
    network: str,
    verifier: VerifyPayL1Settlement,
    routers: tuple[PayoutRouter, ...],
    engine: Any,
    maker: async_sessionmaker[AsyncSession],
    payer_lookup: PayerLookup | None = None,
    kusdt_verifier: KusdtL1Verifier | None = None,
) -> PaySession:
    lock = session_lock_key(session_id)
    token = secrets.token_hex(16)
    if not await redis.set(lock, token, nx=True, ex=SESSION_LOCK_TTL_SECONDS):
        raise PayApiError(409, "confirm_in_progress", "another confirmation of this session is in progress")
    try:
        session = await _load_session(redis, session_id)
        _check_confirmable(session, _now())
        is_kusdt = (session.settlement_asset, session.settlement_chain) in DIRECT_KUSDT_RAILS
        kusdt_proof: KusdtTransferProof | None = None
        if txid is not None:
            if is_kusdt:
                if network != TESTNET_PAY_NETWORK or session.network != TESTNET_PAY_NETWORK:
                    raise PayApiError(422, "unsupported_rail", "kusdt:kaspa is available on kaspa:testnet-10 only")
                if session.covenant_id != TN10_KUSDT_COVENANT_ID or session.amount_token_units is None:
                    raise PayApiError(422, "unsupported_rail", "session is missing valid Testnet 10 kUSDT instructions")
                if kusdt_verifier is None:
                    raise PayApiError(422, "unsupported_rail", "kusdt:kaspa verifier is unavailable on this network")
                if session.created_at_daa is None:
                    raise PayApiError(
                        503,
                        "rpc_unavailable",
                        "the session has no creation DAA score, so payment age cannot be checked",
                    )
                claim = _TxidClaim(txid=txid, session_id=session_id)
                await _claim_txid(redis, claim)
                await _check_ledger(redis, claim, maker)
                claimed_output: int | None = None
                try:
                    proof = await kusdt_verifier.verify(
                        txid=txid,
                        merchant_address=session.settlement_address,
                        expected_amount_units=session.amount_token_units,
                        min_daa_depth=get_settings().kusdt_tn10_min_daa_depth,
                        network=network,
                        covenant_id=session.covenant_id,
                    )
                    if not proof.verified or proof.output_index is None:
                        raise _kusdt_verification_failure(proof)
                    # Payment age, exactly like kas:kaspa: fail closed unless the accepting block DAA score is
                    # known and the kUSDT transaction was accepted no earlier than this session was created.
                    block_daa = proof.accepting_block_daa_score
                    if not isinstance(block_daa, int) or isinstance(block_daa, bool):
                        raise PayApiError(
                            402,
                            "l1_daa_score_missing",
                            "verification did not report the payment's block DAA score; age unknown",
                        )
                    if block_daa < session.created_at_daa:
                        raise PayApiError(
                            402,
                            "l1_tx_predates_session",
                            "this payment was accepted before the session was created",
                        )
                    # Recorded before the claim so an unexpected failure mid-claim still releases this session's lock.
                    claimed_output = proof.output_index
                    await _claim_kusdt_output(redis, txid, proof.output_index, session_id)
                except BaseException:
                    # Any rejection or unexpected error: drop the txid locks (and this session's output lock, if it
                    # took one) so a corrected retry can use the txid. Another session's output lock is never touched.
                    await _release_txid(redis, claim)
                    if claimed_output is not None:
                        await _delete_if_held(redis, kusdt_output_lock_key(txid, claimed_output), session_id)
                    raise
                await _persist_txid(redis, claim)
                await _persist_kusdt_output(redis, txid, proof.output_index, session_id)
                kusdt_proof = proof
            else:
                if session.created_at_daa is None:
                    raise PayApiError(
                        503,
                        "rpc_unavailable",
                        "the session has no creation DAA score, so payment age cannot be checked",
                    )
                claim = _TxidClaim(txid=txid, session_id=session_id)
                await _claim_txid(redis, claim)
                await _check_ledger(redis, claim, maker)
                await _verify_l1(redis, claim, session, verifier, engine)
                await _persist_txid(redis, claim)
        payer_address = await _payer_address(payer_lookup, txid) if txid is not None else None
        # One settlement per session, even if the session lock expired during a slow verification.
        guard = session_settled_key(session_id)
        reference = txid if txid is not None else sandbox_ref(session_id)
        if not await redis.set(guard, reference, nx=True, ex=SETTLED_RETENTION_SECONDS):
            raise PayApiError(409, "session_already_settled", "this checkout session is already settled")
        try:
            return await _settle(
                redis,
                session,
                network=network,
                txid=txid,
                routers=routers,
                now=_now(),
                maker=maker,
                payer_address=payer_address,
                kusdt_proof=kusdt_proof,
            )
        except BaseException:
            await _delete_if_held(redis, guard, reference)
            if kusdt_proof is not None and txid is not None and kusdt_proof.output_index is not None:
                await _delete_if_held(redis, kusdt_output_lock_key(txid, kusdt_proof.output_index), session_id)
            raise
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
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    payer_lookup: Annotated[PayerLookup | None, Depends(get_payer_lookup)],
    kusdt_verifier: Annotated[KusdtL1Verifier | None, Depends(get_kusdt_verifier)],
) -> JSONResponse:
    try:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        body = await _parse_body(request, ConfirmRequest)
        txid = body.txid.lower() if body.txid is not None else None
        if (txid is None) == (not body.sandbox_simulate):
            raise PayApiError(422, "confirm_mode_invalid", "send exactly one of txid or sandbox_simulate=true")
        if body.sandbox_simulate and not is_sandbox_network(network):
            raise PayApiError(403, "sandbox_simulate_forbidden", "sandbox_simulate is testnet-10 only")
        _require_pay_network(network)
        session = await _load_session(redis, session_id)
        if (session.settlement_asset, session.settlement_chain) in DIRECT_KUSDT_RAILS:
            if network != TESTNET_PAY_NETWORK or session.network != TESTNET_PAY_NETWORK:
                raise PayApiError(422, "unsupported_rail", "kusdt:kaspa is available on kaspa:testnet-10 only")
            if txid is None:
                raise PayApiError(422, "kusdt_txid_required", "kusdt:kaspa settles only with a Testnet 10 L1 txid")
        if session.network != network:
            raise PayApiError(403, "pay_network_mismatch", f"this session was created on {session.network}")
        if session.stablecoin_settlement is not None:
            # Live stablecoin session: ONLY the non-custodial 2-output bind (never the direct-KAS / sandbox path).
            if txid is None:
                raise PayApiError(
                    422, "stablecoin_txid_required", "a stablecoin checkout settles only with the buyer's 2-output txid"
                )
            return _session_response(await _confirm_stablecoin(request, redis, maker, session, txid))
        if txid is not None and (session.settlement_asset, session.settlement_chain) in STABLECOIN_RAILS:
            raise PayApiError(
                422,
                "stablecoin_sandbox_only",
                "this stablecoin session is a TN10 demo: it settles only with sandbox_simulate (KasGate never takes a "
                "stablecoin deposit; live usdc:base / usdt:trc20 checkout is non-custodial)",
            )
        _check_confirmable(session, _now())
        if body.sandbox_simulate and not session.demo:
            raise PayApiError(403, "sandbox_simulate_forbidden", "sandbox_simulate needs a demo session on testnet-10")
        if txid is not None and session.demo and session.kas_usd_rate_source != "oracle":
            raise PayApiError(
                422,
                "demo_fallback_rate_sandbox_only",
                "this demo session was quoted with the fallback rate and can settle only with sandbox_simulate",
            )
        settled = await _confirm_locked(
            redis,
            session_id,
            txid,
            network,
            verifier,
            routers,
            engine,
            maker,
            payer_lookup,
            kusdt_verifier=kusdt_verifier,
        )
    except PayApiError as exc:
        return exc.response()
    except RedisError:
        return PayApiError(503, "service_unavailable", "session store unavailable").response()
    return _session_response(settled)


MAX_QUOTE_REFRESHES: Final = 10
MAX_SESSION_LIFETIME_SECONDS: Final = 86_400


async def _check_refresh_allowed(maker: async_sessionmaker[AsyncSession], session: PaySession) -> None:
    """A session opened from a payment link refreshes only while the link is active and its merchant is active;
    any other session refreshes only while its registered merchant (if any) is active. Fails closed on DB errors."""
    from app.pay_links import link_status as pay_link_status

    try:
        async with maker() as db:
            if session.pay_link_id is not None:
                row = (
                    await db.execute(
                        select(PayLink, Merchant.is_active)
                        .join(Merchant, Merchant.id == PayLink.merchant_id)
                        .where(PayLink.id == uuid.UUID(session.pay_link_id))
                    )
                ).one_or_none()
                if row is None:
                    raise PayApiError(410, "pay_link_inactive", "this payment link is inactive")
                link, merchant_active = row
                status = pay_link_status(link)
                if status == "completed":
                    raise PayApiError(409, "pay_link_completed", "this single-use payment link has already been paid")
                if status in ("inactive", "expired") or not merchant_active:
                    raise PayApiError(
                        410,
                        "pay_link_" + (status if status != "active" else "inactive"),
                        "this payment link is no longer active",
                    )
                return
            try:
                merchant_uuid = uuid.UUID(session.merchant_id)
            except ValueError:
                return
            active = (
                await db.execute(select(Merchant.is_active).where(Merchant.id == merchant_uuid))
            ).scalar_one_or_none()
            if active is False:
                raise PayApiError(403, "merchant_disabled", "merchant account is disabled")
    except (SQLAlchemyError, OSError):
        raise PayApiError(503, "service_unavailable", "the payment link could not be checked; retry") from None


# ---------------------------------------------------------------- Pay v2: 1-click quote refresh


async def _maybe_emit_expired(maker: async_sessionmaker[AsyncSession], session: PaySession) -> None:
    """payment.expired (once per session and quote window) when an unpaid checkout's quote has expired."""
    state, _ = display_state(session)
    if state != "quote_expired" or session.status == "settled":
        return
    await enqueue_payment_expired(
        maker,
        merchant_id=session.merchant_id,
        session_id=session.session_id,
        expires_at=session.expires_at,
        data={
            **order_event_data(session),
            "expires_at": session.expires_at,
            "display_state": "quote_expired",
        },
    )


@router.post("/sessions/{session_id}/refresh", dependencies=[Depends(limit_by_ip(RATE_LIMIT_PAY))])
async def refresh_session(
    session_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    network: Annotated[str, Depends(get_pay_network)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    engine: Annotated[Any, Depends(get_pay_engine)],
) -> JSONResponse:
    """Re-quote an unpaid (or quote-expired) checkout session at the current KAS/USD rate and restart its lock window.

    Exact integer-sompi arithmetic (the same ceiling quote as session creation, plus a fresh payment-id nonce). 409
    once a payment was detected, bound, confirmed or settled, and for live stablecoin sessions (provider fixed-rate).
    """
    try:
        _require_pay_network(network)
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise _not_found()
        lock = session_lock_key(session_id)
        token = secrets.token_hex(16)
        if not await redis.set(lock, token, nx=True, ex=SESSION_LOCK_TTL_SECONDS):
            raise PayApiError(409, "confirm_in_progress", "a confirmation of this session is in progress")
        try:
            session = await _load_session(redis, session_id)
            if (session.settlement_asset, session.settlement_chain) in DIRECT_KUSDT_RAILS and (
                network != TESTNET_PAY_NETWORK or session.network != TESTNET_PAY_NETWORK
            ):
                raise PayApiError(422, "unsupported_rail", "kusdt:kaspa is available on kaspa:testnet-10 only")
            if session.network != network:
                raise PayApiError(403, "pay_network_mismatch", f"this session was created on {session.network}")
            if session.status != "pending" or session.stablecoin_settlement is not None:
                raise PayApiError(
                    409,
                    "session_not_refreshable",
                    "only an unpaid checkout session can refresh its quote"
                    if session.stablecoin_settlement is None
                    else "a stablecoin checkout uses the provider's fixed-rate quote; open a new checkout instead",
                )
            if await redis.exists(session_settled_key(session_id)):
                raise PayApiError(409, "session_already_settled", "this checkout session is already settled")
            now = _now()
            if session.refresh_count >= MAX_QUOTE_REFRESHES or now >= datetime.fromisoformat(
                session.created_at
            ) + timedelta(seconds=MAX_SESSION_LIFETIME_SECONDS):
                raise PayApiError(
                    409,
                    "refresh_limit_reached",
                    "this checkout session can no longer refresh its quote; open a new checkout",
                )
            await _check_refresh_allowed(maker, session)
            rate, source = await _rate(oracle, allow_fallback=session.demo)
            amount = Decimal(session.amount_usd)
            refresh_local: dict[str, str | None] = {}
            if session.fiat_currency is not None and session.fiat_currency != "USD" and session.fiat_amount is not None:
                from app.fiat_fx import fiat_to_usd, http_client_of, usd_rate_for

                usd_rate = await usd_rate_for(redis, http_client_of(request.app.state), session.fiat_currency)
                amount = fiat_to_usd(Decimal(session.fiat_amount), usd_rate)
                refresh_local = {
                    "amount_usd": format(amount, "f"),
                    "usd_fiat_rate": format(usd_rate, "f"),
                }
            if session.filing_currency is not None:
                refresh_local["kas_filing_rate_at_sale"] = await filing_rate_snapshot(
                    request, redis, rate, session.filing_currency
                )
            base_quote = quote_sompi(amount, rate)
            if base_quote < get_settings().min_output_sompi:
                raise PayApiError(
                    422,
                    "amount_below_min_output",
                    f"amount_usd quotes {base_quote} sompi; a Kaspa payment output must be at least "
                    f"{get_settings().min_output_sompi} sompi",
                )
            old_quote_key = active_quote_key(session.deposit_address, session.quoted_sompi)
            quoted_sompi = await _reserve_quote(redis, session.deposit_address, base_quote, session_id)
            refreshed = session.model_copy(
                update={
                    "refresh_count": session.refresh_count + 1,
                    "quoted_sompi": quoted_sompi,
                    "kas_usd_rate": format(rate, "f"),
                    "kas_usd_rate_source": source,
                    "expires_at": _iso(now + timedelta(seconds=SESSION_TTL_SECONDS)),
                    "rate_locked_at": _iso(now),
                    "rate_expires_at": _iso(now + timedelta(seconds=RATE_LOCK_SECONDS)),
                    "rate_lock_seconds": RATE_LOCK_SECONDS,
                    "created_at_daa": await _current_daa(engine) or session.created_at_daa,
                    "underpaid_amount_sompi": 0,
                    **refresh_local,
                    **pay_figures(quoted_sompi, amount, rate).as_session_fields(),
                }
            )
            await redis.set(
                session_key(session_id),
                refreshed.model_dump_json(),
                ex=SESSION_TTL_SECONDS + EXPIRED_RETENTION_SECONDS,
            )
            if quoted_sompi != session.quoted_sompi:
                await _delete_if_held(redis, old_quote_key, session_id)
        finally:
            await _delete_if_held(redis, lock, token)
        await _update_refreshed_order(maker, refreshed)
        if refreshed.pay_link_id is not None:
            # Keep a single-use link's open-session claim alive as long as the refreshed session can be paid.
            from app.pay_links import SINGLE_USE_CLAIM_TTL_SECONDS, single_use_claim_key

            try:
                key = single_use_claim_key(refreshed.pay_link_id)
                if _text(await redis.get(key)) == refreshed.session_id:
                    await redis.expire(key, SINGLE_USE_CLAIM_TTL_SECONDS)
            except RedisError:
                logger.warning("could not extend the payment link claim of %s", refreshed.session_id)
    except PayApiError as exc:
        return exc.response()
    except RedisError:
        return PayApiError(503, "service_unavailable", "session store unavailable").response()
    return _session_response(refreshed)


async def _update_refreshed_order(maker: async_sessionmaker[AsyncSession], session: PaySession) -> None:
    """Best effort: the persisted pending order (if any) follows the refreshed quote."""
    try:
        async with maker.begin() as db:
            await db.execute(
                update(PayOrder)
                .where(PayOrder.session_id == session.session_id, PayOrder.status == "pending")
                .values(
                    gross_sompi=session.quoted_sompi,
                    kas_usd_rate=Decimal(session.kas_usd_rate),
                    amount_usd=Decimal(session.amount_usd),
                    price_currency=session.fiat_currency,
                    fiat_amount=None if session.fiat_amount is None else Decimal(session.fiat_amount),
                    usd_fiat_rate=None if session.usd_fiat_rate is None else Decimal(session.usd_fiat_rate),
                    filing_currency=session.filing_currency,
                    kas_filing_rate_at_sale=(
                        None if session.kas_filing_rate_at_sale is None else Decimal(session.kas_filing_rate_at_sale)
                    ),
                    platform_fee_sompi=session.platform_fee_sompi or 0,
                    platform_fee_usd=Decimal(session.platform_fee_usd or "0"),
                    net_settlement_sompi=session.net_settlement_sompi or session.quoted_sompi,
                    net_settlement_usd=Decimal(session.net_settlement_usd or session.amount_usd),
                    rate_locked_at=datetime.fromisoformat(session.rate_locked_at or session.created_at),
                    rate_expires_at=datetime.fromisoformat(session.rate_expires_at or session.expires_at),
                )
            )
    except (SQLAlchemyError, OSError, ValueError):
        logger.warning("could not update the refreshed order %s", session.session_id, exc_info=True)
