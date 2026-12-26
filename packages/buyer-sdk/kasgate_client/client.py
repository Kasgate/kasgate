"""KasGateClient: an httpx.AsyncClient wrapper that pays x402 `kaspa-exact-v1` challenges automatically."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import kaspa
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr
from typing_extensions import Self

from .atomic import (
    AtomicTwoOutputPayment,
    TransactionSubmitter,
    broadcast_atomic_two_output,
    build_atomic_two_output_transaction,
    validate_atomic_two_output,
)
from .catalog import CatalogPage, DiscoverResult, filter_items_by_min_score
from .challenge import decode_challenge, validate_challenge
from .constants import (
    CATALOG_DEFAULT_LIMIT,
    CATALOG_MAX_LIMIT,
    CATALOG_MAX_PAGES,
    CATALOG_PATH,
    CATALOG_TIMEOUT_SECONDS,
    DEFAULT_MAX_NETWORK_FEE_SOMPI,
    DEFAULT_MAX_PRICE_SOMPI,
    DEFAULT_MAX_REDELIVERIES,
    DEFAULT_MAX_SIGNATURE_HEADER_BYTES,
    DEFAULT_MIN_OUTPUT_SOMPI,
    DEFAULT_PAID_READ_TIMEOUT_SECONDS,
    DEFAULT_UTXO_QUARANTINE_SECONDS,
    DIRECT_L1_MIN_SOMPI,
    DIRECTORY_PATH,
    FEE_VERSION,
    GATEWAY_MAX_HEADER_BYTES,
    GATEWAY_MAX_RAW_TX_CHARS,
    HEADER_EXPECTED_PRICE_SOMPI,
    HEADER_FEE_VERSION,
    HEADER_MAX_DRIFT_BPS,
    HEADER_MAX_PRICE_SOMPI,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    MANIFEST_TIMEOUT_SECONDS,
    MAX_DRIFT_BPS_LIMIT,
    MAX_RETRY_AFTER_SECONDS,
    NETWORK_ADDRESS_PREFIX,
    NETWORK_TYPE,
    RECEIPTS_PATH,
    WELL_KNOWN_X402_PATH,
)
from .credit import (
    CREDIT_CHALLENGE_PATH,
    CREDIT_EXTENSION,
    CREDIT_STATUS_PATH,
    DEFAULT_CREDIT_PAGE_BUDGET,
    HEADER_CREDIT,
    MAX_CREDIT_PAGE_BUDGET,
    MAX_STATUS_CREDITS,
    BuyerCreditItem,
    BuyerCreditStatus,
    CreditConfirmation,
    CreditObservation,
    CreditStatusChallenge,
    CreditStatusRequest,
    FailedDeliveryCreditHint,
    judge_credit,
    observe_credit,
    validate_credit_challenge,
)
from .exceptions import (
    ConfigurationError,
    InsufficientPrepaidBalanceError,
    InvalidBalanceSignatureError,
    InvalidChallengeError,
    KasGateError,
    LocalSpendCapError,
    PaymentExpiredError,
    PaymentReceiptError,
    PaymentRejectedError,
    PaymentReplayedError,
    PaymentStatusUnknownError,
    PriceCapExceededError,
    PriceDriftExceededError,
    PrivateEnvelopeInvalid,
    PrivateKeyMismatch,
    PrivateModeUnavailable,
    PrivateResponseInvalid,
    ProtocolMismatchError,
    ReceiptInvalid,
    ReceiptMissing,
    ResponseHashMismatchError,
    TransactionBuildError,
    carries_settlement_receipt,
    error_details,
    mark_payment_in_flight,
    maybe_settled,
)
from .prepaid import (
    BALANCE_PATH,
    CHALLENGE_PATH,
    DEPOSIT_PATH,
    DEPOSIT_QUOTE_PATH,
    HEADER_BALANCE_SIGNATURE,
    HEADER_BALANCE_TIMESTAMP,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    PREPAID_BALANCE_READ_PURPOSE,
    PREPAID_RECEIPT_EXTENSION,
    PREPAID_REFUNDS_READ_PURPOSE,
    REFUND_CHALLENGE_PATH,
    REFUND_STATUS_PATH,
    REFUNDS_PATH,
    PrepaidBalance,
    PrepaidChallenge,
    PrepaidDebitHeader,
    PrepaidDepositQuote,
    PrepaidDepositReceipt,
    PrepaidReceipt,
    PrepaidRefund,
    PrepaidRefundChallenge,
    RefundAction,
    build_prepaid_signed_read_message,
    prepaid_body_hash,
    slug_of,
    validate_debit_challenge,
    validate_refund_challenge,
)
from .private402 import (
    ENCRYPTED_CONTENT_TYPE,
    HEADER_ENCRYPTED,
    PRIVATE_EXTENSION,
    UNSUPPORTED_METHODS,
    InnerMessage,
    Private402Info,
    PrivateCallInfo,
    SealedRequest,
    check_pin,
    header_is_encrypted,
    merge_copies,
    normalize_pin,
    open_response,
    parse_private402,
    seal_request,
)
from .protocol import (
    PaymentRequired,
    PaymentResponse,
    PaymentSignature,
    decode_header_bytes,
    kas_to_sompi,
    min_price_sompi,
    payer_proof_message,
    payment_payload,
)
from .receipt import (
    ChannelDeliveryReceipt,
    DeliveryReceipt,
    normalize_request_target,
    parse_delivery_receipt,
    parse_x_kasgate_receipt_header,
    pick_header_or_trailer_receipt,
    verify_receipt,
)
from .spend_caps import (
    HEADER_AGENT_BUDGET_KEY,
    SpendReservation,
    UtcDailySpendLedger,
    default_spend_ledger_path,
    normalize_gateway_origin,
    parse_kas_cap_to_sompi,
    should_attach_agent_budget_key,
    validate_agent_budget_key,
)
from .transaction import BuiltPayment, build_payment_transaction
from .trials import (
    HEADER_TRIAL_CALL,
    HEADER_TRIAL_OFFER,
    HEADER_TRIAL_RECEIPT,
    TRIAL_CHALLENGE_PATH,
    TRIAL_RECEIPT_EXTENSION,
    TRIAL_STATUS_PATH,
    TrialCallHeader,
    TrialChallenge,
    TrialReceipt,
    TrialStatus,
    validate_trial_challenge,
)
from .utxo import RpcUtxoProvider, UtxoLedger, UtxoProvider

RECEIPT_EXTENSION = "kasgate_receipt"
PAYMENT_IN_FLIGHT_EXTENSION = "kasgate_payment_in_flight"
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_PRIVATE_KEY_RE = re.compile(r"^(?:0x)?([0-9a-fA-F]{64})$")
_SEALED_EXTENSION = "kasgate_private_sealed"
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_PRIVATE_BODY_KWARGS = ("content", "json", "data", "files", "params")
_BUILD_REQUEST_KWARGS = (
    "content",
    "data",
    "files",
    "json",
    "params",
    "headers",
    "cookies",
    "timeout",
    "extensions",
)
_DECRYPTED_DROPPED_HEADERS = frozenset(
    {
        "content-type",
        "content-length",
        "content-encoding",
        "transfer-encoding",
        HEADER_ENCRYPTED.lower(),
    }
)


@dataclass(frozen=True, slots=True)
class _PrivateCall:
    """One logical Private 402 call: the published key, the plaintext request, and the non-body httpx kwargs.

    Every HTTP send seals a fresh envelope (fresh ephemeral key and nonce), so request envelope bytes are never
    resent and a response is only accepted for the exact envelope it answers.
    """

    info: Private402Info
    url: httpx.URL
    method: str
    target: str
    message: InnerMessage = field(repr=False)
    cache_key: tuple[str, str]
    kwargs: dict[str, Any] = field(repr=False)

    def seal(self, kwargs: dict[str, Any]) -> tuple[dict[str, Any], SealedRequest]:
        sealed = seal_request(self.info, self.method, self.target, self.message)
        headers = httpx.Headers(kwargs.get("headers") or {})
        for name in ("content-type", "content-length", HEADER_ENCRYPTED):
            if name in headers:
                del headers[name]
        headers["Content-Type"] = ENCRYPTED_CONTENT_TYPE
        headers[HEADER_ENCRYPTED] = "1"
        sealed_kwargs = {
            key: value
            for key, value in kwargs.items()
            if key not in _PRIVATE_BODY_KWARGS
        }
        sealed_kwargs["headers"] = headers
        sealed_kwargs["content"] = sealed.envelope
        return sealed_kwargs, sealed


class PaymentReceipt(BaseModel):
    """What was paid for a successful call. Attached to `response.extensions['kasgate_receipt']`."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tx_id: StrictStr
    network: StrictStr
    payer_address: StrictStr
    pay_to: StrictStr
    fee_to: StrictStr
    amount_sompi: int
    merchant_sompi: int
    fee_sompi: int
    network_fee_sompi: int
    usd_value_at_settlement: Decimal
    response_sha256: StrictStr
    response_hash_header: StrictStr | None
    response_hash_match: StrictBool | None


def prepaid_receipt_of(response: httpx.Response) -> PrepaidReceipt | None:
    """The CONTRACT v2.11 debit receipt attached by `KasGateClient.prepaid_request`, if any."""
    receipt = response.extensions.get(PREPAID_RECEIPT_EXTENSION)
    return receipt if isinstance(receipt, PrepaidReceipt) else None


def trial_receipt_of(response: httpx.Response) -> TrialReceipt | None:
    """The CONTRACT v2.12 free-trial receipt of a call answered from a trial (automatic or `trial_request`)."""
    receipt = response.extensions.get(TRIAL_RECEIPT_EXTENSION)
    return receipt if isinstance(receipt, TrialReceipt) else None


def receipt_of(response: httpx.Response) -> PaymentReceipt | None:
    return response.extensions.get(RECEIPT_EXTENSION)


def payment_in_flight_of(response: httpx.Response) -> bool:
    """True when the SDK signed and sent a payment for this response and quarantined the tx without any settlement
    receipt header (a non-2xx answer such as 400 or 504): the funds may be spent, so budget callers must commit."""
    return response.extensions.get(PAYMENT_IN_FLIGHT_EXTENSION) is True


def private_call_of(response: httpx.Response) -> PrivateCallInfo | None:
    """The kasgate-private-402-v1 wire record of a decrypted private call (envelopes, kid, upstream status), if any."""
    info = response.extensions.get(PRIVATE_EXTENSION)
    return info if isinstance(info, PrivateCallInfo) else None


class KasGateClient:
    """Drop-in async HTTP client that transparently pays HTTP 402 challenges.

    Safety properties:
      * `max_price_sompi` is a hard circuit breaker checked against the recomputed total before any UTXO is fetched
        or anything is signed. A per-call `max_price_kas` can only tighten it, never raise it.
      * At most one payment is made per call; a 402 after paying raises instead of paying again.
      * Payments are serialised per client so concurrent calls never select the same UTXOs.
      * `max_network_fee_sompi` bounds the miner fee on top of the quoted price.
      * CONTRACT v2.1 floor: both outputs are at least `min_output_sompi` (taken from the gateway's
        `/v1/directory` manifest unless pinned in the constructor; contract default 20_000_000 as fallback), so no
        price below 3 * floor (0.6 KAS) is ever paid. An expired challenge is refused before anything is signed.
      * CONTRACT v2 nonce binding: the signed transaction carries `kasgate:v1:<nonce>` as its payload and the nonce
        is echoed in PAYMENT-SIGNATURE. A 402 `payment_expired` triggers exactly one re-challenge (the expired
        nonce never reached the node, so nothing was spent).
      * Redelivery: a settled payment whose upstream failed (5xx) is re-presented with the same signature up to
        `max_redeliveries` times, for idempotent methods only.
      * CONTRACT v2.12 free trials: with `use_free_trials` (default on) a 402 that offers a free trial is answered
        with ONE signed trial call before anything is paid. The signed text is rebuilt locally from this request and
        carries no amount, so a trial signature can never move coins. When the trial is used up (or refused) the
        gateway's normal 402 is paid as usual.
    """

    def __init__(
        self,
        private_key_hex: str,
        network: str = "kaspa:testnet-10",
        rpc_url: str | None = None,
        max_price_sompi: int = DEFAULT_MAX_PRICE_SOMPI,
        *,
        max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
        min_output_sompi: int | None = None,
        max_redeliveries: int = DEFAULT_MAX_REDELIVERIES,
        pinned_fee_to: str | None = None,
        unavailable_retry_delay: float | None = None,
        max_signature_header_bytes: int = DEFAULT_MAX_SIGNATURE_HEADER_BYTES,
        utxo_provider: UtxoProvider | None = None,
        utxo_quarantine_seconds: float = DEFAULT_UTXO_QUARANTINE_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        use_free_trials: bool = True,
        auto_confirm_credit: bool = False,
        credit_page_budget: int = DEFAULT_CREDIT_PAGE_BUDGET,
        verify_response_hash: bool = False,
        verify_receipt: bool = False,
        receipt_signing_pubkey: str | None = None,
        receipt_signing_pubkeys: list[Any] | None = None,
        paid_read_timeout_seconds: float = DEFAULT_PAID_READ_TIMEOUT_SECONDS,
        private_mode: bool = False,
        private_pins: Mapping[str, str] | None = None,
        auto_vault_route: bool = True,
        max_per_call_kas: Decimal | str | float | None = None,
        daily_limit_kas: Decimal | str | float | None = None,
        spend_ledger_path: str | Path | None = None,
        agent_budget_key: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        gateway_url: str | None = None,
        **httpx_kwargs: Any,
    ) -> None:
        if network not in NETWORK_ADDRESS_PREFIX:
            raise ConfigurationError(f"unsupported network {network!r}")
        if (
            not isinstance(max_price_sompi, int)
            or isinstance(max_price_sompi, bool)
            or max_price_sompi <= 0
        ):
            raise ConfigurationError("max_price_sompi must be a positive integer")
        if max_network_fee_sompi < 0 or (
            min_output_sompi is not None and min_output_sompi < 1
        ):
            raise ConfigurationError(
                "max_network_fee_sompi must be >= 0 and min_output_sompi >= 1"
            )
        if max_redeliveries < 0:
            raise ConfigurationError("max_redeliveries must be >= 0")
        if (
            not isinstance(credit_page_budget, int)
            or isinstance(credit_page_budget, bool)
            or not 1 <= credit_page_budget <= MAX_CREDIT_PAGE_BUDGET
        ):
            raise ConfigurationError(
                f"credit_page_budget must be an integer within 1..{MAX_CREDIT_PAGE_BUDGET}"
            )
        if not 1_000 <= max_signature_header_bytes <= GATEWAY_MAX_HEADER_BYTES:
            raise ConfigurationError(
                f"max_signature_header_bytes must be within 1000..{GATEWAY_MAX_HEADER_BYTES}"
            )
        match = (
            _PRIVATE_KEY_RE.fullmatch(private_key_hex.strip())
            if isinstance(private_key_hex, str)
            else None
        )
        if match is None:
            raise ConfigurationError(
                "private_key_hex must be a 64-character hex string"
            )
        try:
            self._private_key = kaspa.PrivateKey(match.group(1))
        except Exception as exc:
            raise ConfigurationError(
                "private_key_hex is not a valid secp256k1 secret key"
            ) from exc

        self.network = network
        self.max_price_sompi = max_price_sompi
        self.max_network_fee_sompi = max_network_fee_sompi
        self.min_output_sompi = min_output_sompi  # None = read DirectoryManifest.min_output_sompi per gateway
        self.max_redeliveries = max_redeliveries
        self.use_free_trials = bool(use_free_trials)
        self.auto_confirm_credit = bool(auto_confirm_credit)
        self.credit_page_budget = credit_page_budget
        self.verify_response_hash = bool(verify_response_hash)
        self.verify_receipt = bool(verify_receipt)
        self.receipt_signing_pubkey = receipt_signing_pubkey
        self.receipt_signing_pubkeys = receipt_signing_pubkeys
        if (
            self.verify_receipt
            and not self.receipt_signing_pubkey
            and not self.receipt_signing_pubkeys
        ):
            raise ConfigurationError(
                "verify_receipt=True requires receipt_signing_pubkey or receipt_signing_pubkeys"
            )
        self._manifest_floors: dict[str, int] = {}
        self.unavailable_retry_delay = unavailable_retry_delay
        self.max_signature_header_bytes = max_signature_header_bytes
        self.pinned_fee_to = pinned_fee_to.strip().lower() if pinned_fee_to else None
        self.address: str = self._private_key.to_address(
            NETWORK_TYPE[network]
        ).to_string()

        self._rpc_provider: RpcUtxoProvider | None = None
        if utxo_provider is None:
            self._rpc_provider = RpcUtxoProvider(network, rpc_url)
            utxo_provider = self._rpc_provider
        self._utxo_provider: UtxoProvider = utxo_provider
        self._ledger = UtxoLedger(utxo_quarantine_seconds)
        self._last_refunds_read_timestamp = 0
        self._pay_lock = asyncio.Lock()
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(**httpx_kwargs)
        )
        # Dual-rate 402 handshake: opt into fee version 2 (1.0 %) explicitly on every gateway request.
        self._http.headers[HEADER_FEE_VERSION] = str(FEE_VERSION)
        self.auto_vault_route = auto_vault_route
        self._prepaid_known: set[str] = set()
        if (
            not isinstance(paid_read_timeout_seconds, (int, float))
            or isinstance(paid_read_timeout_seconds, bool)
            or paid_read_timeout_seconds <= 0
        ):
            raise ConfigurationError(
                "paid_read_timeout_seconds must be a positive number"
            )
        self.paid_read_timeout_seconds = float(paid_read_timeout_seconds)
        if not isinstance(private_mode, bool):
            raise ConfigurationError("private_mode must be a bool")
        self.private_mode = private_mode
        try:
            self.private_pins: dict[str, str] = {
                str(slug): normalize_pin(pin)
                for slug, pin in (private_pins or {}).items()
            }
        except ValueError as exc:
            raise ConfigurationError(f"private_pins: {exc}") from exc

        raw_max_per_call: object = (
            max_per_call_kas
            if max_per_call_kas is not None
            else os.environ.get("KASGATE_MAX_PER_CALL_KAS")
        )
        self.max_per_call_sompi: int | None = (
            parse_kas_cap_to_sompi(raw_max_per_call, "KASGATE_MAX_PER_CALL_KAS")
            if raw_max_per_call is not None
            else None
        )

        raw_daily_limit: object = (
            daily_limit_kas
            if daily_limit_kas is not None
            else os.environ.get("KASGATE_DAILY_LIMIT_KAS")
        )
        self.daily_limit_sompi: int | None = (
            parse_kas_cap_to_sompi(raw_daily_limit, "KASGATE_DAILY_LIMIT_KAS")
            if raw_daily_limit is not None
            else None
        )
        self.spend_ledger: UtcDailySpendLedger | None = (
            UtcDailySpendLedger(
                spend_ledger_path
                if spend_ledger_path is not None
                else default_spend_ledger_path(),
                now_fn=now_fn,
            )
            if self.daily_limit_sompi is not None
            else None
        )

        raw_agent_budget_key: object = (
            agent_budget_key
            if agent_budget_key is not None
            else os.environ.get("KASGATE_AGENT_BUDGET_KEY")
        )
        self._agent_budget_key: str | None = (
            validate_agent_budget_key(raw_agent_budget_key)
            if raw_agent_budget_key is not None
            else None
        )
        raw_gateway_url: object = (
            gateway_url if gateway_url is not None else os.environ.get("KASGATE_GATEWAY_URL")
        )
        self._agent_budget_key_gateway_origin: str | None = normalize_gateway_origin(
            raw_gateway_url, "gateway_url"
        )
        self._private_keys: dict[tuple[str, str], Private402Info] = {}

    def __repr__(self) -> str:
        return f"KasGateClient(address={self.address!r}, network={self.network!r}, max_price_sompi={self.max_price_sompi})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()
        if self._rpc_provider is not None:
            await self._rpc_provider.aclose()

    # ------------------------------------------------------------------ KasGate Pay: atomic 2-output payment

    async def pay_atomic_two_output(
        self,
        *,
        deposit_address: str,
        swap_input_sompi: int,
        treasury_address: str,
        protocol_fee_sompi: int,
        max_total_sompi: int | None = None,
        submit: TransactionSubmitter | None = None,
        payload: bytes | None = None,
    ) -> AtomicTwoOutputPayment:
        """Pay a KasGate Pay stablecoin settlement: ONE signed Kaspa L1 transaction with Output 1 = exactly
        ``swap_input_sompi`` to ``deposit_address``, Output 2 = exactly ``protocol_fee_sompi`` to
        ``treasury_address`` and change (if any, >= 0.3 KAS) back to this client's address, then broadcast it.

        Both amounts must be strict positive ints (u64), both addresses lowercase, checksum-valid and on this client's
        network (``kaspatest:`` / ``kaspa:``), distinct from each other and from the buyer's own address; all of
        this is checked before any UTXO is fetched. The spend (Output 1 + Output 2; the network fee comes on top) is held to this client's circuit breaker exactly
        like a 402 payment: above ``max_price_sompi`` it raises ``PriceCapExceededError`` before any UTXO is fetched
        (raise the client's ``max_price_sompi`` for a larger settlement). ``max_total_sompi`` optionally sets a
        tighter cap on Output 1 + Output 2; it can never loosen ``max_price_sompi``.
        ``submit`` broadcasts the signed ``kaspa.Transaction``; default: this client's wRPC node (required when a
        custom ``utxo_provider`` was given). Payments are serialised with 402 payments and share the UTXO ledger.
        Hand the returned ``tx_id`` to ``POST /v1/pay/stablecoin/settlements/{id}/payment`` as ``buyer_kas_txid``.
        """
        floor = (
            self.min_output_sompi
            if self.min_output_sompi is not None
            else DEFAULT_MIN_OUTPUT_SOMPI
        )
        validate_atomic_two_output(
            network=self.network,
            deposit_address=deposit_address,
            swap_input_sompi=swap_input_sompi,
            treasury_address=treasury_address,
            protocol_fee_sompi=protocol_fee_sompi,
            payer_address=self.address,
            min_output_sompi=floor,
            max_total_sompi=max_total_sompi,
        )
        total = swap_input_sompi + protocol_fee_sompi
        if total > self.max_price_sompi:
            raise PriceCapExceededError(total, self.max_price_sompi)
        self._assert_local_per_call_cap(total)
        submitter = submit
        if submitter is None and self._rpc_provider is not None:
            submitter = self._rpc_provider.submit
        if submitter is None:
            raise ConfigurationError(
                "pay_atomic_two_output needs submit=... when the client was built with a custom utxo_provider"
            )
        async with self._pay_lock:
            local_reservation = self._reserve_local_daily_spend(
                total, slug="atomic-two-output", rail="atomic-two-output"
            )
            broadcast_attempted = False
            built_tx_id: str | None = None
            try:
                confirmed = await self._utxo_provider(self.address)
                entries = self._ledger.available(confirmed)
                payment = build_atomic_two_output_transaction(
                private_key=self._private_key,
                network=self.network,
                utxo_entries=entries,
                deposit_address=deposit_address,
                swap_input_sompi=swap_input_sompi,
                treasury_address=treasury_address,
                protocol_fee_sompi=protocol_fee_sompi,
                max_network_fee_sompi=self.max_network_fee_sompi,
                min_output_sompi=floor,
                max_total_sompi=max_total_sompi,
                payload=payload,
                )
                built_tx_id = payment.tx_id
                try:
                    broadcast_attempted = True
                    await broadcast_atomic_two_output(payment, submitter)
                except BaseException:
                    # The node may or may not have the transaction: hide its inputs, never trust its change.
                    self._ledger.quarantine(payment)
                    raise
                self._ledger.mark_spent(payment)
                if self.spend_ledger is not None:
                    self.spend_ledger.finalize_reservation(local_reservation, payment.tx_id)
            except BaseException:
                if self.spend_ledger is not None:
                    if broadcast_attempted:
                        self.spend_ledger.finalize_reservation(local_reservation, built_tx_id)
                    else:
                        self.spend_ledger.release_reservation(local_reservation)
                raise
        return payment

    # ------------------------------------------------------------------ public HTTP verbs

    @staticmethod
    def _build_price_pin_headers(
        *,
        expected_price_sompi: int | None,
        max_drift_bps: int | None,
        max_price_sompi: int | None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if expected_price_sompi is not None:
            if (
                isinstance(expected_price_sompi, bool)
                or not isinstance(expected_price_sompi, int)
                or expected_price_sompi <= 0
            ):
                raise ConfigurationError(
                    "expected_price_sompi must be a positive integer"
                )
            headers[HEADER_EXPECTED_PRICE_SOMPI] = str(expected_price_sompi)
        if max_drift_bps is not None:
            if (
                isinstance(max_drift_bps, bool)
                or not isinstance(max_drift_bps, int)
                or max_drift_bps < 0
                or max_drift_bps > MAX_DRIFT_BPS_LIMIT
            ):
                raise ConfigurationError(
                    f"max_drift_bps must be an integer between 0 and {MAX_DRIFT_BPS_LIMIT}"
                )
            if expected_price_sompi is None:
                raise ConfigurationError("max_drift_bps requires expected_price_sompi")
            headers[HEADER_MAX_DRIFT_BPS] = str(max_drift_bps)
        if max_price_sompi is not None:
            if (
                isinstance(max_price_sompi, bool)
                or not isinstance(max_price_sompi, int)
                or max_price_sompi <= 0
            ):
                raise ConfigurationError("max_price_sompi must be a positive integer")
            headers[HEADER_MAX_PRICE_SOMPI] = str(max_price_sompi)
        return headers

    @staticmethod
    def _raise_if_price_drift_409(response: httpx.Response) -> None:
        if response.status_code != 409:
            return
        try:
            body = response.json()
        except Exception:
            return
        if not isinstance(body, dict):
            return
        detail = body.get("detail")
        if isinstance(detail, dict):
            body = detail
        code = body.get("code") or body.get("error")
        if code != "price_drift_exceeded":
            return
        quoted = body.get("quoted_price_sompi")
        expected = body.get("expected_price_sompi")
        max_allowed = body.get("max_allowed_price_sompi")
        raise PriceDriftExceededError(
            str(body.get("message") or "quoted endpoint price exceeds buyer price pin"),
            quoted_price_sompi=quoted
            if isinstance(quoted, int) and not isinstance(quoted, bool)
            else None,
            expected_price_sompi=expected
            if isinstance(expected, int) and not isinstance(expected, bool)
            else None,
            max_allowed_price_sompi=max_allowed
            if isinstance(max_allowed, int) and not isinstance(max_allowed, bool)
            else None,
            response=response,
        )

    async def request(
        self,
        method: str,
        url: str | httpx.URL,
        *,
        max_price_kas: Decimal | str | float | None = None,
        expected_pay_to: str | None = None,
        expected_price_sompi: int | None = None,
        max_drift_bps: int | None = None,
        max_price_sompi: int | None = None,
        private_mode: bool | None = None,
        private_pin: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request, paying a 402 challenge if there is one.

        With Private 402 (`private_mode=True` here or on the client; testnet-10 only) the request body is encrypted to
        the endpoint's published X25519 key and the response is decrypted locally; see `_prepare_private` for the
        key checks and the fail-closed rules. Payment headers stay in the clear.

        A response that carries `X-KasGate-Credit` (a paid call that failed for good and was credited, CONTRACT
        v2.14) gets a `CreditObservation`, read with `credit_of(response)`. The header is an unsigned hint: it is
        `confirmed` only after the signed credit status lists it (`confirm_credit`, or automatically with
        `auto_confirm_credit`, which then reads signed status pages, one fresh challenge each, only when a hint arrived).
        """
        pin_headers = self._build_price_pin_headers(
            expected_price_sompi=expected_price_sompi,
            max_drift_bps=max_drift_bps,
            max_price_sompi=max_price_sompi,
        )
        if pin_headers:
            merged_headers = httpx.Headers(kwargs.get("headers"))
            for key, value in pin_headers.items():
                merged_headers[key] = value
            kwargs["headers"] = merged_headers
        private = await self._prepare_private(
            method, url, kwargs, private_mode, private_pin
        )
        if private is None:
            response = await self._paid_request(
                method,
                url,
                max_price_kas=max_price_kas,
                expected_pay_to=expected_pay_to,
                **kwargs,
            )
        else:
            response = await self._paid_request(
                method,
                private.url,
                max_price_kas=max_price_kas,
                expected_pay_to=expected_pay_to,
                private=private,
                **private.kwargs,
            )
            response = self._open_private(response, private)
        try:
            await self._observe_credit(response, url)
        except BaseException as exc:
            # A cancellation or an error (e.g. a transport error of the signed credit status read) after a paid send:
            # the payment already went out, so budget callers must not release their reservation.
            if self._is_paid_response(response):
                mark_payment_in_flight(exc)
            raise
        return response

    @staticmethod
    def _is_paid_response(response: httpx.Response) -> bool:
        """True when the request behind this response carried a payment (PAYMENT-SIGNATURE or a prepaid debit)."""
        try:
            headers = response.request.headers
        except (
            RuntimeError
        ):  # pragma: no cover - a response that was not produced by a request
            return False
        return HEADER_PAYMENT_SIGNATURE in headers or HEADER_PREPAID_DEBIT in headers

    async def _paid_request(
        self,
        method: str,
        url: str | httpx.URL,
        *,
        max_price_kas: Decimal | str | float | None = None,
        expected_pay_to: str | None = None,
        private: _PrivateCall | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        cap = self._effective_cap(max_price_kas)
        self._require_replayable(kwargs)

        response = await self._send(method, url, kwargs, private)
        self._raise_if_price_drift_409(response)
        if (
            response.status_code == 402
            and self.use_free_trials
            and HEADER_TRIAL_OFFER in response.headers
        ):
            if private is not None:
                self._check_402_copies(response, private)
            tried = await self._trial_call(
                method, url, kwargs, strict=False, private=private
            )
            if tried is not None:
                await response.aclose()
                if trial_receipt_of(tried) is not None or tried.status_code < 400:
                    return tried  # answered from the free trial (a refunded 5xx included); nothing paid
                if tried.status_code == 402:
                    response = tried  # trial used up or refused: the gateway's normal 402, paid below
                else:
                    await (
                        tried.aclose()
                    )  # e.g. 429 trial rate limit or 409: pay instead
                    response = await self._send(method, url, kwargs, private)
        for attempt in range(2):
            if response.status_code != 402:
                return response
            if private is not None:
                self._check_402_copies(response, private)
            challenge = decode_challenge(response)
            if challenge is None:
                return response
            await response.aclose()

            floor = await self._resolve_min_output(url)
            merchant, fee = validate_challenge(
                challenge,
                network=self.network,
                cap_sompi=cap,
                min_output_sompi=floor,
                pinned_fee_to=self.pinned_fee_to,
                expected_pay_to=expected_pay_to,
            )
            routed = await self._vault_route(
                method, url, kwargs, challenge, cap, private
            )
            if routed is not None:
                return routed
            try:
                async with self._pay_lock:
                    return await self._pay_and_retry(
                        method, url, kwargs, challenge, merchant, fee, floor, private
                    )
            except PaymentExpiredError:
                if attempt == 1:
                    raise
                # The gateway forgot the nonce before touching the node: nothing was broadcast. Ask for a fresh one.
                response = await self._send(method, url, kwargs, private)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _vault_route(
        self,
        method: str,
        url: str | httpx.URL,
        kwargs: dict[str, Any],
        challenge: PaymentRequired,
        cap: int,
        private: _PrivateCall | None,
    ) -> httpx.Response | None:
        """Fee schedule v2 routing: a call below 20 KAS (`DIRECT_L1_MIN_SOMPI`) is paid from this client's prepaid
        balance at the endpoint (vault / voucher) instead of a direct L1 payment, whose 0.2 KAS minimum fee would
        exceed 1.0 %. Only endpoints where this client already funded or used a prepaid balance are tried, so a buyer
        without one sends no extra request. Returns None to pay on L1: auto-routing is off, the call is 20 KAS or
        more, Private 402 is on, or the balance cannot cover the call (nothing is debited then). Nothing is ever
        funded here."""
        if (
            not self.auto_vault_route
            or private is not None
            or challenge.total_sompi >= DIRECT_L1_MIN_SOMPI
        ):
            return None
        target = httpx.URL(str(url))
        key = self._prepaid_key(self._origin(target), target.raw_path.decode("ascii"))
        if key is None or key not in self._prepaid_known:
            return None
        try:
            return await self._prepaid_call(method, url, cap, kwargs, None)
        except InsufficientPrepaidBalanceError:
            self._prepaid_known.discard(key)
            return None

    @staticmethod
    def _prepaid_key(origin: str, path: str) -> str | None:
        try:
            return f"{origin}|{slug_of(path.split('?', 1)[0])}"
        except InvalidChallengeError:
            return None

    async def _resolve_min_output(self, url: str | httpx.URL) -> int:
        """Return the output floor: the pinned constructor value, else the gateway manifest, else the default."""
        if self.min_output_sompi is not None:
            return self.min_output_sompi
        target = httpx.URL(str(url))
        origin = f"{target.scheme}://{target.netloc.decode('ascii')}"
        cached = self._manifest_floors.get(origin)
        if cached is not None:
            return cached
        try:
            response = await self._http.get(
                origin + DIRECTORY_PATH, timeout=MANIFEST_TIMEOUT_SECONDS
            )
            body: Any = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return DEFAULT_MIN_OUTPUT_SOMPI
        floor = body.get("min_output_sompi") if isinstance(body, Mapping) else None
        network = body.get("network") if isinstance(body, Mapping) else None
        if (
            isinstance(floor, int)
            and not isinstance(floor, bool)
            and 1 <= floor <= self.max_price_sompi
            and network == self.network
        ):
            self._manifest_floors[origin] = floor
            return floor
        return DEFAULT_MIN_OUTPUT_SOMPI

    async def get(self, url: str | httpx.URL, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str | httpx.URL, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str | httpx.URL, **kwargs: Any) -> httpx.Response:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str | httpx.URL, **kwargs: Any) -> httpx.Response:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str | httpx.URL, **kwargs: Any) -> httpx.Response:
        return await self.request("DELETE", url, **kwargs)

    async def discover(
        self,
        gateway_url: str | httpx.URL,
        *,
        query: str | None = None,
        limit: int = CATALOG_DEFAULT_LIMIT,
        cursor: str | None = None,
        follow_pages: bool = True,
        well_known: bool = False,
        min_score: int | None = None,
    ) -> DiscoverResult:
        """Fetch the public catalog of listed endpoints. This never pays and never signs.

        By default every page is followed (up to CATALOG_MAX_PAGES) and `next_cursor` is None.
        Pass `follow_pages=False` to return a single page and keep `next_cursor` for the caller.
        Endpoints priced above `max_price_sompi` are included in `items` and omitted from `payable`.
        `min_score` (0-100) is sent as `GET /v1/catalog?min_score=N` and applied again client-side.
        When it is set, listings with a null score (new sellers) are excluded.
        """
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= CATALOG_MAX_LIMIT
        ):
            raise ConfigurationError(
                f"limit must be an integer from 1 to {CATALOG_MAX_LIMIT}"
            )
        if query is not None and (not isinstance(query, str) or len(query) > 120):
            raise ConfigurationError("query must be a string of at most 120 characters")
        if cursor is not None and (not isinstance(cursor, str) or not cursor.strip()):
            raise ConfigurationError("cursor must be a non-empty string")
        if min_score is not None and (
            not isinstance(min_score, int)
            or isinstance(min_score, bool)
            or not 0 <= min_score <= 100
        ):
            raise ConfigurationError("min_score must be an integer from 0 to 100")
        origin = str(gateway_url).rstrip("/")
        path = WELL_KNOWN_X402_PATH if well_known else CATALOG_PATH
        collected: list[Any] = []
        next_cursor = cursor
        pages = 0
        last_page: CatalogPage | None = None
        while True:
            pages += 1
            if pages > CATALOG_MAX_PAGES:
                raise ProtocolMismatchError(
                    f"catalog pagination exceeded {CATALOG_MAX_PAGES} pages"
                )
            params: dict[str, Any] = {"limit": limit}
            if query:
                params["q"] = query
            if next_cursor:
                params["cursor"] = next_cursor
            if min_score is not None:
                params["min_score"] = min_score
            try:
                response = await self._http.get(
                    origin + path, params=params, timeout=CATALOG_TIMEOUT_SECONDS
                )
            except httpx.HTTPError as exc:
                raise ProtocolMismatchError(
                    f"catalog request failed: {type(exc).__name__}"
                ) from exc
            if response.status_code != 200:
                raise ProtocolMismatchError(f"catalog answered {response.status_code}")
            try:
                last_page = CatalogPage.model_validate(response.json())
            except (ValueError, TypeError) as exc:
                raise ProtocolMismatchError("catalog returned an invalid body") from exc
            collected.extend(last_page.items)
            if not follow_pages or last_page.next_cursor is None:
                break
            next_cursor = last_page.next_cursor
        assert last_page is not None
        if follow_pages:
            page = last_page.model_copy(
                update={"items": collected, "next_cursor": None, "limit": limit}
            )
        else:
            page = last_page
        if min_score is not None:
            page = page.model_copy(
                update={"items": filter_items_by_min_score(page.items, min_score)}
            )
        return DiscoverResult(catalog=page, max_price_sompi=self.max_price_sompi)

    # ------------------------------------------------------------------ prepaid credit (CONTRACT v2.11)

    @staticmethod
    def _origin(url: httpx.URL) -> str:
        return f"{url.scheme}://{url.netloc.decode('ascii')}"

    def _absolute(self, url: str | httpx.URL) -> httpx.URL:
        return self._http.build_request("GET", url).url

    async def prepaid_deposit(
        self,
        gateway_url: str | httpx.URL,
        slug: str,
        amount_sompi: int,
        *,
        expected_pay_to: str | None = None,
    ) -> PrepaidDepositReceipt:
        """Deposit `amount_sompi` (the TOTAL, >= 0.6 KAS) to the merchant behind `slug` and return the receipt.

        The deposit is a kaspa-exact-v1 split payment checked exactly like a per-call payment (exact merchant and
        treasury outputs, fee floor, pinned fee_to, expiry). The credit is the merchant share only. `amount_sompi`
        is the explicit ceiling for this one payment; `max_price_sompi` does not apply to deposits.
        """
        if (
            not isinstance(amount_sompi, int)
            or isinstance(amount_sompi, bool)
            or amount_sompi <= 0
        ):
            raise ConfigurationError("amount_sompi must be a positive integer")
        origin = self._origin(self._absolute(gateway_url))
        floor = await self._resolve_min_output(origin)
        if amount_sompi < min_price_sompi(floor):
            raise ConfigurationError(
                f"a deposit must be at least {min_price_sompi(floor)} sompi"
            )
        quoted = await self._http.post(
            origin + DEPOSIT_QUOTE_PATH,
            json={
                "slug": slug,
                "payer_address": self.address,
                "amount_sompi": amount_sompi,
            },
        )
        if quoted.status_code != 201:
            code, message = error_details(quoted)
            raise PaymentRejectedError(quoted.status_code, code, message, quoted)
        try:
            quote = PrepaidDepositQuote.model_validate(quoted.json())
        except ValueError as exc:
            raise InvalidChallengeError(
                f"deposit quote cannot be decoded: {exc}"
            ) from exc
        challenge = quote.required
        merchant, fee = validate_challenge(
            challenge,
            network=self.network,
            cap_sompi=amount_sompi,
            min_output_sompi=floor,
            pinned_fee_to=self.pinned_fee_to,
            expected_pay_to=expected_pay_to,
        )
        if (
            quote.slug != slug
            or quote.payer_address != self.address
            or challenge.total_sompi != amount_sompi
            or int(quote.credit_sompi) != merchant
            or int(quote.fee_sompi) != fee
        ):
            raise InvalidChallengeError(
                "deposit quote does not match the requested deposit"
            )
        self._assert_local_per_call_cap(challenge.total_sompi)
        async with self._pay_lock:
            local_reservation = self._reserve_local_daily_spend(
                challenge.total_sompi, slug=slug, rail="prepaid-deposit"
            )
            try:
                confirmed = await self._utxo_provider(self.address)
                entries = self._ledger.available(confirmed)
                built = self._build(challenge, entries, merchant, fee, floor)
                header = self._signature_header(built, challenge.nonce)
            except BaseException:
                # Nothing signed was sent yet: release the reservation.
                self._release_local_reservation(local_reservation)
                raise
            deposit_timeout = self._paid_retry_timeout()
            try:
                paid = await self._http.post(
                    origin + DEPOSIT_PATH,
                    headers={HEADER_PAYMENT_SIGNATURE: header},
                    timeout=deposit_timeout,
                )
                if self._is_node_unavailable(paid):
                    await asyncio.sleep(self._retry_delay(paid))
                    paid = await self._http.post(
                        origin + DEPOSIT_PATH,
                        headers={HEADER_PAYMENT_SIGNATURE: header},
                        timeout=deposit_timeout,
                    )
            except self._SIGNED_REQUEST_AMBIGUOUS as exc:
                self._unknown_after_signed(built, exc)
            except BaseException as exc:
                # Includes cancellation and transport errors that are not in _SIGNED_REQUEST_AMBIGUOUS: the signed
                # deposit may already have left this process, so budget callers must not release their reservation.
                self._ledger.quarantine(built)
                mark_payment_in_flight(exc)
                raise
            # The signed deposit was sent: keep the reservation (payment_in_flight included).
            self._finalize_local_reservation(local_reservation, built.tx_id)
            receipt = self._finish_deposit(paid, built, merchant)
            self._prepaid_known.add(f"{origin}|{slug}")
            return receipt

    def _finish_deposit(
        self, response: httpx.Response, built: BuiltPayment, credit: int
    ) -> PrepaidDepositReceipt:
        status = response.status_code
        if status not in (200, 201):
            code, message = error_details(response)
            if status == 409:
                self._ledger.quarantine(built)
                raise PaymentReplayedError(
                    status, code, message, response, payment_in_flight=True
                )
            if status == 402 and code == "payment_expired":
                raise PaymentExpiredError(status, code, message, response)
            quarantined = status != 402 or code == "tx_rejected"
            if quarantined:
                self._ledger.quarantine(built)
            raise PaymentRejectedError(
                status, code, message, response, payment_in_flight=quarantined
            )
        raw_receipt = response.headers.get(HEADER_PAYMENT_RESPONSE)
        try:
            if raw_receipt is None:
                raise ValueError("no PAYMENT-RESPONSE header")
            parsed = PaymentResponse.from_header(raw_receipt)
            receipt = PrepaidDepositReceipt.model_validate(response.json())
        except ValueError as exc:
            self._ledger.quarantine(built)
            raise PaymentReceiptError(
                f"deposit receipt cannot be decoded: {exc}",
                response,
                built.tx_id,
                payment_in_flight=True,
            ) from exc
        if (
            parsed.txId != built.tx_id
            or parsed.network != self.network
            or receipt.tx_id != built.tx_id
            or int(receipt.credit_sompi) != credit
        ):
            self._ledger.quarantine(built)
            raise PaymentReceiptError(
                "deposit receipt does not match the transaction we signed",
                response,
                built.tx_id,
                payment_in_flight=True,
            )
        self._ledger.mark_spent(built)
        return receipt

    def _signed_read_headers(
        self, url: httpx.URL, slug: str, *, purpose: str, timestamp: int | None = None
    ) -> dict[str, str]:
        """Headers for a buyer-signed read (X-KasGate-Balance-Timestamp + X-KasGate-Balance-Signature).

        Signs `build_prepaid_signed_read_message` for this gateway's domain, this address, `slug`, the time and
        `purpose`: a read only, it authorises no payment, debit or refund. `purpose` is
        `PREPAID_BALANCE_READ_PURPOSE` for GET /balance and `PREPAID_REFUNDS_READ_PURPOSE` for GET /refunds/status;
        a signature for one cannot be reused on the other. `timestamp` defaults to now (callers that must never
        repeat one, like the single-use refunds-status read, pass their own)."""
        if timestamp is None:
            timestamp = int(time.time())
        message = build_prepaid_signed_read_message(
            domain=url.netloc.decode("ascii").lower(),
            address=self.address,
            slug=slug,
            timestamp=timestamp,
            purpose=purpose,
        )
        return {
            HEADER_BALANCE_TIMESTAMP: str(timestamp),
            HEADER_BALANCE_SIGNATURE: kaspa.sign_message(message, self._private_key),
        }

    @staticmethod
    def _raise_signed_read_error(response: httpx.Response) -> None:
        """Raise a typed error for a failed signed or public prepaid read. 401 invalid_balance_signature
        (unsigned, invalid, expired or cross-purpose) is InvalidBalanceSignatureError."""
        code, message = error_details(response)
        if response.status_code == 401 and code == "invalid_balance_signature":
            raise InvalidBalanceSignatureError(401, code, message, response)
        raise PaymentRejectedError(response.status_code, code, message, response)

    async def prepaid_balance(
        self, gateway_url: str | httpx.URL, slug: str, *, signed: bool = True
    ) -> PrepaidBalance:
        """This key's prepaid balance at the merchant behind `slug`.

        Signed (default): a signed read (see `_signed_read_headers`) that returns the balance and ledger totals.
        `signed=False` is the public read, which only carries `spendable_sompi` and `expires_at`; every other field
        is then None. A reply for another payer address is refused."""
        url = self._absolute(gateway_url)
        origin = self._origin(url)
        response = await self._http.get(
            origin + BALANCE_PATH,
            params={"slug": slug, "payer_address": self.address},
            headers=self._signed_read_headers(
                url, slug, purpose=PREPAID_BALANCE_READ_PURPOSE
            )
            if signed
            else None,
        )
        if response.status_code != 200:
            self._raise_signed_read_error(response)
        try:
            balance = PrepaidBalance.model_validate(response.json())
        except ValueError as exc:
            raise PaymentReceiptError(
                f"prepaid balance cannot be decoded: {exc}", response
            ) from exc
        if balance.payer_address is not None and balance.payer_address != self.address:
            raise PaymentReceiptError(
                "prepaid balance is for another payer address", response
            )
        return balance

    # ------------------------------------------------------------------ failed-delivery credit (CONTRACT v2.14)

    async def credit_status(
        self,
        gateway_url: str | httpx.URL,
        slug: str,
        *,
        before: str | None = None,
        limit: int | None = None,
    ) -> BuyerCreditStatus:
        """One page of this key's failed-delivery credit at the merchant behind `slug`, from the SIGNED credit status.

        Asks for a fresh `credits` challenge (each page consumes one), rebuilds its text locally (this payer, this
        domain, `Action: credits`, amount 0) and signs it with the depositing key; it moves no coins. Returns lifetime
        `credited_sompi`, the unspent call-only `credit_balance_sompi`, `refundable_sompi`, `credit_count` (all
        pages) and one page of `credits`, newest first: `limit` 1..100 (gateway default 10), older than `before` (the
        previous page's `next_cursor`). A buyer with no balance gets zeros and no credits. Raises `PaymentRejectedError`
        (`status_code`/`code` of the gateway answer, e.g. 400 `invalid_cursor`; `PaymentReplayedError` for 409,
        `PaymentExpiredError` for 410), `InvalidChallengeError` for a challenge that is not exactly what was asked for,
        `PaymentReceiptError` for an answer that is not a strict BuyerCreditStatus, and ConfigurationError for a bad
        `before` or `limit`.
        """
        try:
            page = CreditStatusRequest.model_validate(
                {
                    "nonce": "0" * 32,
                    "signature": "0" * 128,
                    "before": before,
                    "limit": limit,
                }
            )
        except ValueError as exc:
            raise ConfigurationError(
                f"before must be a cursor string of at most 512 characters and limit an integer within "
                f"1..{MAX_STATUS_CREDITS}"
            ) from exc
        url = self._absolute(gateway_url)
        origin = self._origin(url)
        challenged = await self._http.post(
            origin + CREDIT_CHALLENGE_PATH,
            json={"slug": slug, "payer_address": self.address},
        )
        if challenged.status_code != 201:
            code, message = error_details(challenged)
            raise PaymentRejectedError(
                challenged.status_code, code, message, challenged
            )
        try:
            challenge = CreditStatusChallenge.model_validate(challenged.json())
        except ValueError as exc:
            raise InvalidChallengeError(
                f"credits challenge cannot be decoded: {exc}"
            ) from exc
        validate_credit_challenge(
            challenge,
            domain=url.netloc.decode("ascii").lower(),
            address=self.address,
            slug=slug,
        )
        signed = CreditStatusRequest(
            nonce=challenge.nonce,
            signature=kaspa.sign_message(challenge.message, self._private_key),
            before=page.before,
            limit=page.limit,
        )
        response = await self._http.post(
            origin + CREDIT_STATUS_PATH, json=signed.body()
        )
        if response.status_code != 200:
            code, message = error_details(response)
            if response.status_code == 409 and code == "challenge_replayed":
                raise PaymentReplayedError(409, code, message, response)
            if response.status_code == 410:
                raise PaymentExpiredError(410, code, message, response)
            raise PaymentRejectedError(response.status_code, code, message, response)
        try:
            status = BuyerCreditStatus.model_validate(response.json())
        except ValueError as exc:
            raise PaymentReceiptError(
                f"credit status cannot be decoded: {exc}", response
            ) from exc
        if status.merchant_id != challenge.merchant_id:
            raise PaymentReceiptError(
                "credit status is for another merchant than the signed challenge",
                response,
            )
        if page.limit is not None and len(status.credits) > page.limit:
            raise PaymentReceiptError(
                "credit status lists more credits than the requested limit", response
            )
        return status

    async def _walk_credit_status(
        self, gateway_url: str | httpx.URL, slug: str, hint: FailedDeliveryCreditHint
    ) -> tuple[BuyerCreditStatus, list[BuyerCreditItem], bool, int]:
        """Read signed status pages (100 each, a fresh challenge per page) until the hinted credit_id or txId shows up,
        the last page is read or `credit_page_budget` pages are spent (restart and re-walk included).

        Returns (newest page, every item read, complete, pages read). `complete` means every credit counted by
        `credit_count` was listed. A 400 `invalid_cursor` restarts from the newest page once; a full walk that listed
        fewer credits than `credit_count` (credits added while paging) is walked again once. Other errors raise.
        """
        pages = 0
        restarted = False
        rewalked = False
        while True:
            first: BuyerCreditStatus | None = None
            seen: dict[uuid.UUID, BuyerCreditItem] = {}
            cursors: set[str] = set()
            cursor: str | None = None
            complete = False
            found = False
            while pages < self.credit_page_budget:
                try:
                    page = await self.credit_status(
                        gateway_url, slug, before=cursor, limit=MAX_STATUS_CREDITS
                    )
                except PaymentRejectedError as exc:
                    if (
                        exc.status_code == 400
                        and exc.code == "invalid_cursor"
                        and cursor is not None
                        and not restarted
                    ):
                        pages += 1
                        restarted = True
                        first, seen, cursors, cursor = None, {}, set(), None
                        continue
                    raise
                pages += 1
                if first is None:
                    first = page
                elif page.merchant_id != first.merchant_id:
                    raise PaymentReceiptError(
                        "credit status pages are for different merchants", None
                    )
                for item in page.credits:
                    if seen.setdefault(item.credit_id, item) != item:
                        raise PaymentReceiptError(
                            "credit status pages list one credit_id twice, differently",
                            None,
                        )
                if any(
                    item.credit_id == hint.creditId or item.tx_id == hint.txId
                    for item in page.credits
                ):
                    found = True
                    break
                if page.next_cursor is None:
                    complete = True
                    break
                if page.next_cursor in cursors:
                    raise PaymentReceiptError(
                        "credit status pages do not advance", None
                    )
                cursors.add(page.next_cursor)
                cursor = page.next_cursor
            if first is None:
                raise PaymentReceiptError(
                    "the credit page budget ran out before a status page was read", None
                )
            if found or not complete:
                return first, list(seen.values()), complete, pages
            if first.credit_count <= len(seen):
                return first, list(seen.values()), True, pages
            if rewalked or pages >= self.credit_page_budget:
                return first, list(seen.values()), False, pages
            rewalked = True

    async def confirm_credit(
        self,
        gateway_url: str | httpx.URL,
        slug: str,
        credit: CreditObservation | FailedDeliveryCreditHint | httpx.Response,
        *,
        baseline_credited_sompi: int | None = None,
    ) -> CreditObservation:
        """Check an `X-KasGate-Credit` hint against the gateway's signed credit status before calling it real.

        `credit` is the response (or its `credit_of(...)` observation, or a bare hint) of a call to `slug`. The signed
        status is read page by page (100 per page, one fresh challenge each, at most `credit_page_budget` pages) and
        must be for the hinted merchant and list the hinted `creditId` with the hinted txId, amount and reason at
        `slug`. Only if the walk could not see every credit (budget spent, or `credit_count` above what was listed
        after one re-walk) can `baseline_credited_sompi` (the `credited_sompi` read before the call) confirm it by
        increase. Returns a new observation: `confirmed`, or `unconfirmed` with the reason in `confirmation` (credit not
        listed, details differ, gateway 429/503/410/409/400, unreachable, malformed answer). An `invalid` observation
        stays invalid. Never raises for gateway or network problems; a bad `credit` or baseline argument is a
        ConfigurationError.
        """
        observation = self._as_observation(credit)
        if observation.hint is None or observation.status == "invalid":
            return observation
        if baseline_credited_sompi is not None and (
            isinstance(baseline_credited_sompi, bool)
            or not isinstance(baseline_credited_sompi, int)
            or baseline_credited_sompi < 0
        ):
            raise ConfigurationError(
                "baseline_credited_sompi must be a non-negative integer or None"
            )
        try:
            first, items, complete, pages = await self._walk_credit_status(
                gateway_url, slug, observation.hint
            )
        except PaymentRejectedError as exc:
            confirmation = CreditConfirmation(
                confirmed=False,
                basis="none",
                baseline_credited_sompi=baseline_credited_sompi,
                http_status=exc.status_code,
                error_code=exc.code[:64],
                detail=f"the signed credit status was refused (HTTP {exc.status_code} {exc.code[:64]}); the credit is unverified",
            )
        except (
            httpx.HTTPError,
            KasGateError,
            ValueError,
            TypeError,
            UnicodeError,
        ) as exc:
            confirmation = CreditConfirmation(
                confirmed=False,
                basis="none",
                baseline_credited_sompi=baseline_credited_sompi,
                detail=f"the signed credit status check failed ({type(exc).__name__}); the credit is unverified",
            )
        else:
            confirmation = judge_credit(
                observation.hint,
                first,
                slug=slug,
                baseline_credited_sompi=baseline_credited_sompi,
                credits=items,
                complete=complete,
                pages_read=pages,
            )
        return CreditObservation(
            status="confirmed" if confirmation.confirmed else "unconfirmed",
            hint=observation.hint,
            confirmation=confirmation,
        )

    @staticmethod
    def _as_observation(
        credit: CreditObservation | FailedDeliveryCreditHint | httpx.Response,
    ) -> CreditObservation:
        if isinstance(credit, httpx.Response):
            found = credit.extensions.get(CREDIT_EXTENSION)
            if not isinstance(found, CreditObservation):
                raise ConfigurationError(
                    "the response carries no X-KasGate-Credit hint"
                )
            return found
        if isinstance(credit, FailedDeliveryCreditHint):
            return CreditObservation(status="hint", hint=credit)
        if isinstance(credit, CreditObservation):
            return credit
        raise ConfigurationError(
            "credit must be a response, a CreditObservation or a FailedDeliveryCreditHint"
        )

    async def _observe_credit(
        self, response: httpx.Response, url: str | httpx.URL
    ) -> None:
        """Attach the credit observation of `response` (never raises, never leaves a header unexamined)."""
        raw = response.headers.get(HEADER_CREDIT)
        if raw is None:
            return
        receipt = receipt_of(response)
        observation = observe_credit(
            raw,
            status_code=response.status_code,
            tx_id=None if receipt is None else receipt.tx_id,
            merchant_sompi=None if receipt is None else receipt.merchant_sompi,
        )
        if observation is None:
            return
        if self.auto_confirm_credit and observation.status == "hint":
            try:
                target = self._absolute(url)
                slug = slug_of(target.raw_path.decode("ascii"))
                observation = await self.confirm_credit(
                    self._origin(target), slug, observation
                )
            except (KasGateError, ValueError, UnicodeError) as exc:
                observation = CreditObservation(
                    status="unconfirmed",
                    hint=observation.hint,
                    confirmation=CreditConfirmation(
                        confirmed=False,
                        basis="none",
                        detail=f"the credit check could not run ({type(exc).__name__}); the credit is unverified",
                    ),
                )
        response.extensions[CREDIT_EXTENSION] = observation

    async def prepaid_request(
        self,
        method: str,
        url: str | httpx.URL,
        *,
        max_price_kas: Decimal | str | float | None = None,
        private_mode: bool | None = None,
        private_pin: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Call a /p/{slug} endpoint paid from the prepaid balance: one signed, single-use debit, no transaction.

        The SDK asks for the debit challenge, rebuilds its text from this very request (domain, payer, method,
        path + query, body hash) and the price cap, and only then signs it. The response carries the
        X-KasGate-Prepaid-Receipt, also available as `prepaid_receipt_of(response)`; a failed upstream (no response
        or 5xx) is refunded by the gateway and the receipt says `refunded`. Nothing is retried automatically.
        With Private 402 the debit's body hash covers the one sealed request envelope that is sent.
        """
        cap = self._effective_cap(max_price_kas)
        self._require_replayable(kwargs)
        private = await self._prepare_private(
            method, url, kwargs, private_mode, private_pin
        )
        if private is None:
            return await self._prepaid_call(method, url, cap, kwargs, None)
        sealed_kwargs, sealed = private.seal(private.kwargs)
        response = await self._prepaid_call(
            method, private.url, cap, sealed_kwargs, sealed
        )
        return self._open_private(response, private)

    async def _prepaid_call(
        self,
        method: str,
        url: str | httpx.URL,
        cap: int,
        kwargs: dict[str, Any],
        sealed: SealedRequest | None,
    ) -> httpx.Response:
        request = self._http.build_request(method, url, **kwargs)
        body = request.read()
        path = request.url.raw_path.decode("ascii")
        origin = self._origin(request.url)
        method = request.method.upper()
        challenged = await self._http.post(
            origin + CHALLENGE_PATH,
            json={
                "slug": slug_of(path),
                "payer_address": self.address,
                "method": method,
                "path": path,
                "body_hash": prepaid_body_hash(body),
            },
        )
        if challenged.status_code != 201:
            code, message = error_details(challenged)
            if code == "insufficient_balance":
                raise InsufficientPrepaidBalanceError(
                    challenged.status_code, code, message, challenged
                )
            raise PaymentRejectedError(
                challenged.status_code, code, message, challenged
            )
        try:
            challenge = PrepaidChallenge.model_validate(challenged.json())
        except ValueError as exc:
            raise InvalidChallengeError(
                f"prepaid challenge cannot be decoded: {exc}"
            ) from exc
        validate_debit_challenge(
            challenge,
            domain=request.url.netloc.decode("ascii").lower(),
            address=self.address,
            method=method,
            path=path,
            body_hash=prepaid_body_hash(body),
            cap_sompi=cap,
        )
        signature = kaspa.sign_message(challenge.message, self._private_key)
        request.headers[HEADER_PREPAID_DEBIT] = PrepaidDebitHeader(
            nonce=challenge.nonce, signature=signature
        ).to_header()
        try:
            response = await self._http.send(request)
        except BaseException as exc:
            # The signed debit may already have reached the gateway: budget callers must not release.
            mark_payment_in_flight(exc)
            raise
        if sealed is not None:
            response.extensions[_SEALED_EXTENSION] = sealed
        raw_receipt = response.headers.get(HEADER_PREPAID_RECEIPT)
        if (
            sealed is not None
            and response.status_code == 402
            and raw_receipt is not None
        ):
            # Private mode: a handler 402 is an encrypted 200, so a plaintext 402 that carries the debit receipt is
            # a debited call that failed. Never return it as data.
            code, message = error_details(response)
            raise PaymentRejectedError(402, code, message, response)
        if raw_receipt is None:
            code, message = error_details(response)
            if response.status_code == 409:
                raise PaymentReplayedError(
                    409, code, message, response, payment_in_flight=True
                )
            if response.status_code == 402 and code == "insufficient_balance":
                raise InsufficientPrepaidBalanceError(402, code, message, response)
            if response.status_code == 402 and code == "payment_expired":
                raise PaymentExpiredError(402, code, message, response)
            if response.status_code in (402, 503):
                raise PaymentRejectedError(
                    response.status_code,
                    code,
                    message,
                    response,
                    payment_in_flight=response.status_code == 503,
                )
            if 200 <= response.status_code < 300:
                raise PaymentReceiptError(
                    "prepaid call succeeded without a debit receipt",
                    response,
                    payment_in_flight=True,
                )
            return response
        try:
            receipt = PrepaidReceipt.from_header(raw_receipt)
        except ValueError as exc:
            raise PaymentReceiptError(
                f"prepaid receipt cannot be decoded: {exc}", response
            ) from exc
        if (
            receipt.nonce != challenge.nonce
            or receipt.amountSompi != challenge.amount_sompi
        ):
            raise PaymentReceiptError(
                "prepaid receipt does not match the signed debit", response
            )
        digest, header, match = self._settlement_hash(response)
        filled = receipt.model_copy(
            update={
                "response_sha256": digest,
                "response_hash_header": header,
                "response_hash_match": match,
            }
        )
        response.extensions[PREPAID_RECEIPT_EXTENSION] = filled
        known = self._prepaid_key(origin, path)
        if known is not None:
            self._prepaid_known.add(known)
        await self._enforce_delivery_receipt(
            response, txid=f"prepaid:{receipt.debitId}", nested=receipt.receipt
        )
        return response

    # ------------------------------------------------------------------ prepaid refunds (CONTRACT v2.13)

    async def prepaid_refund_request(
        self, gateway_url: str | httpx.URL, slug: str, amount_sompi: int | None = None
    ) -> PrepaidRefund:
        """Ask the merchant behind `slug` to pay unused credit back to this key's address (all spendable credit
        when `amount_sompi` is None; at least 0.2 KAS). The amount is held at once; the merchant then pays it
        on-chain from their own wallet (no platform fee) and the refund becomes `paid`. Poll `prepaid_refunds`."""
        if amount_sompi is not None and (
            not isinstance(amount_sompi, int)
            or isinstance(amount_sompi, bool)
            or amount_sompi <= 0
        ):
            raise ConfigurationError("amount_sompi must be a positive integer or None")
        return await self._signed_refund(
            gateway_url, slug, "request", amount_sompi, None
        )

    async def prepaid_refund_cancel(
        self, gateway_url: str | httpx.URL, slug: str, refund_id: uuid.UUID | str
    ) -> PrepaidRefund:
        """Withdraw a refund the merchant has not paid yet; the held credit becomes spendable again."""
        return await self._signed_refund(
            gateway_url, slug, "cancel", None, uuid.UUID(str(refund_id))
        )

    async def prepaid_refunds(
        self, gateway_url: str | httpx.URL, slug: str, *, signed: bool = False
    ) -> list[PrepaidRefund]:
        """This key's refunds at the merchant behind `slug`, newest first.

        Default: `GET /v1/prepaid/refunds/status` as a buyer-signed read (the same timestamp and signature headers
        as `prepaid_balance`, Purpose `kasgate:v1:refunds-status-read`; the gateway answers unsigned, invalid or
        cross-purpose calls with 401 `invalid_balance_signature`). The merchant's reject `reason` and payout errors
        are withheld there. With `signed=True` it signs a single-use `status` challenge (moves nothing) and posts
        it, and the rows include them."""
        if signed:
            origin, (_, signed_body) = await self._sign_refund_challenge(
                gateway_url, slug, "status", None, None
            )
            response = await self._http.post(
                origin + REFUND_STATUS_PATH, json=signed_body
            )
        else:
            url = self._absolute(gateway_url)
            origin = self._origin(url)
            # The gateway accepts each refunds-status signature once: never reuse a timestamp within this client.
            timestamp = max(int(time.time()), self._last_refunds_read_timestamp + 1)
            self._last_refunds_read_timestamp = timestamp
            response = await self._http.get(
                origin + REFUND_STATUS_PATH,
                params={"slug": slug, "payer_address": self.address},
                headers=self._signed_read_headers(
                    url, slug, purpose=PREPAID_REFUNDS_READ_PURPOSE, timestamp=timestamp
                ),
            )
        if response.status_code != 200:
            self._raise_signed_read_error(response)
        try:
            return [PrepaidRefund.model_validate(item) for item in response.json()]
        except (ValueError, TypeError) as exc:
            raise InvalidChallengeError(
                f"refund list cannot be decoded: {exc}"
            ) from exc

    async def _signed_refund(
        self,
        gateway_url: str | httpx.URL,
        slug: str,
        action: RefundAction,
        amount_sompi: int | None,
        refund_id: uuid.UUID | None,
    ) -> PrepaidRefund:
        origin, (challenge, signed) = await self._sign_refund_challenge(
            gateway_url, slug, action, amount_sompi, refund_id
        )
        target = (
            REFUNDS_PATH if refund_id is None else f"{REFUNDS_PATH}/{refund_id}/cancel"
        )
        response = await self._http.post(origin + target, json=signed)
        if response.status_code not in (200, 201):
            code, message = error_details(response)
            if response.status_code == 409 and code == "challenge_replayed":
                raise PaymentReplayedError(409, code, message, response)
            raise PaymentRejectedError(response.status_code, code, message, response)
        try:
            refund = PrepaidRefund.model_validate(response.json())
        except ValueError as exc:
            raise PaymentReceiptError(
                f"refund cannot be decoded: {exc}", response
            ) from exc
        if refund.payer_address != self.address or int(refund.amount_sompi) != int(
            challenge.amount_sompi
        ):
            raise PaymentReceiptError(
                "refund does not match the signed request", response
            )
        return refund

    async def _sign_refund_challenge(
        self,
        gateway_url: str | httpx.URL,
        slug: str,
        action: RefundAction,
        amount_sompi: int | None,
        refund_id: uuid.UUID | None,
    ) -> tuple[str, tuple[PrepaidRefundChallenge, dict[str, str]]]:
        """Fetch, check (validate_refund_challenge) and sign one refund challenge; returns (origin, (challenge,
        {nonce, signature}))."""
        url = self._absolute(gateway_url)
        origin = self._origin(url)
        body: dict[str, Any] = {
            "slug": slug,
            "payer_address": self.address,
            "action": action,
        }
        if amount_sompi is not None:
            body["amount_sompi"] = amount_sompi
        if refund_id is not None:
            body["refund_id"] = str(refund_id)
        headers: dict[str, str] = {}
        if action == "request" and amount_sompi is None:
            # "Refund everything refundable": the gateway derives that amount only for a buyer-signed balance read,
            # because the unsigned challenge never reveals (or acts on) the balance.
            headers = self._signed_read_headers(
                url, slug, purpose=PREPAID_BALANCE_READ_PURPOSE
            )
        challenged = await self._http.post(
            origin + REFUND_CHALLENGE_PATH, json=body, headers=headers
        )
        if challenged.status_code != 201:
            code, message = error_details(challenged)
            if code == "insufficient_balance":
                raise InsufficientPrepaidBalanceError(
                    challenged.status_code, code, message, challenged
                )
            raise PaymentRejectedError(
                challenged.status_code, code, message, challenged
            )
        try:
            challenge = PrepaidRefundChallenge.model_validate(challenged.json())
        except ValueError as exc:
            raise InvalidChallengeError(
                f"refund challenge cannot be decoded: {exc}"
            ) from exc
        validate_refund_challenge(
            challenge,
            domain=url.netloc.decode("ascii").lower(),
            address=self.address,
            slug=slug,
            action=action,
            amount_sompi=amount_sompi,
            refund_id=refund_id,
        )
        signed = {
            "nonce": challenge.nonce,
            "signature": kaspa.sign_message(challenge.message, self._private_key),
        }
        return origin, (challenge, signed)

    # ------------------------------------------------------------------ free trial calls (CONTRACT v2.12)

    async def trial_status(
        self, gateway_url: str | httpx.URL, slug: str
    ) -> TrialStatus:
        """How many free trial calls this key has left on `slug` (public read; never signs)."""
        origin = self._origin(self._absolute(gateway_url))
        response = await self._http.get(
            origin + TRIAL_STATUS_PATH,
            params={"slug": slug, "payer_address": self.address},
        )
        if response.status_code != 200:
            code, message = error_details(response)
            raise PaymentRejectedError(response.status_code, code, message, response)
        return TrialStatus.model_validate(response.json())

    async def trial_request(
        self,
        method: str,
        url: str | httpx.URL,
        *,
        private_mode: bool | None = None,
        private_pin: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Make ONE /p/{slug} call from this key's free trial and never pay: raises PaymentRejectedError (code
        `trial_exhausted`) when no trial call is left. The receipt is `trial_receipt_of(response)`; a failed upstream
        (no response or 5xx) gives the trial call back and the receipt says `refunded`."""
        self._require_replayable(kwargs)
        private = await self._prepare_private(
            method, url, kwargs, private_mode, private_pin
        )
        if private is None:
            response = await self._trial_call(method, url, kwargs, strict=True)
            assert response is not None  # strict mode raises instead of returning None
            return response
        response = await self._trial_call(
            method, private.url, private.kwargs, strict=True, private=private
        )
        assert response is not None
        return self._open_private(response, private)

    async def _trial_call(
        self,
        method: str,
        url: str | httpx.URL,
        kwargs: dict[str, Any],
        *,
        strict: bool,
        private: _PrivateCall | None = None,
    ) -> httpx.Response | None:
        """Ask for a trial challenge, verify it against this exact request, sign it, send the call.

        Returns None (not strict) when the gateway refuses the challenge, e.g. the trial is used up: the caller then
        pays. A challenge that does not match the request is never signed (InvalidChallengeError).
        With Private 402 the trial call carries one sealed envelope, and the signed body hash covers those bytes.
        """
        sealed: SealedRequest | None = None
        if private is not None:
            kwargs, sealed = private.seal(kwargs)
        request = self._http.build_request(method, url, **kwargs)
        body = request.read()
        path = request.url.raw_path.decode("ascii")
        try:
            slug = slug_of(path)
        except InvalidChallengeError:
            if strict:
                raise
            return None
        origin = self._origin(request.url)
        method = request.method.upper()
        body_hash = prepaid_body_hash(body)
        challenged = await self._http.post(
            origin + TRIAL_CHALLENGE_PATH,
            json={
                "slug": slug,
                "payer_address": self.address,
                "method": method,
                "path": path,
                "body_hash": body_hash,
            },
        )
        if challenged.status_code != 201:
            if not strict:
                return None
            code, message = error_details(challenged)
            raise PaymentRejectedError(
                challenged.status_code, code, message, challenged
            )
        try:
            challenge = TrialChallenge.model_validate(challenged.json())
        except ValueError as exc:
            raise InvalidChallengeError(
                f"trial challenge cannot be decoded: {exc}"
            ) from exc
        validate_trial_challenge(
            challenge,
            domain=request.url.netloc.decode("ascii").lower(),
            address=self.address,
            slug=slug,
            method=method,
            path=path,
            body_hash=body_hash,
        )
        signature = kaspa.sign_message(challenge.message, self._private_key)
        request.headers[HEADER_TRIAL_CALL] = TrialCallHeader(
            nonce=challenge.nonce, signature=signature
        ).to_header()
        response = await self._http.send(request)
        if sealed is not None:
            response.extensions[_SEALED_EXTENSION] = sealed
        raw_receipt = response.headers.get(HEADER_TRIAL_RECEIPT)
        if raw_receipt is None:
            if strict:
                code, message = error_details(response)
                if response.status_code == 409:
                    raise PaymentReplayedError(409, code, message, response)
                if response.status_code == 402 and code == "payment_expired":
                    raise PaymentExpiredError(402, code, message, response)
                if response.status_code in (402, 429, 503):
                    raise PaymentRejectedError(
                        response.status_code, code, message, response
                    )
                if 200 <= response.status_code < 300:
                    raise PaymentReceiptError(
                        "trial call succeeded without a trial receipt", response
                    )
            return response
        try:
            receipt = TrialReceipt.from_header(raw_receipt)
        except ValueError as exc:
            raise PaymentReceiptError(
                f"trial receipt cannot be decoded: {exc}", response
            ) from exc
        if receipt.nonce != challenge.nonce:
            raise PaymentReceiptError(
                "trial receipt does not match the signed trial call", response
            )
        response.extensions[TRIAL_RECEIPT_EXTENSION] = receipt
        return response

    # ------------------------------------------------------------------ Private 402 (kasgate-private-402-v1)

    async def _prepare_private(
        self,
        method: str,
        url: str | httpx.URL,
        kwargs: dict[str, Any],
        private_mode: bool | None,
        private_pin: str | None,
    ) -> _PrivateCall | None:
        """Resolve the endpoint's published key before anything is sent, or return None for a plaintext call.

        Key checks (CONTRACTS threat model): the pubkey is 32 bytes and `kid` is the first 16 hex chars of its SHA-256;
        the catalog and directory copies must agree; an optional pin (`private_pin`, or `private_pins[slug]`: a 64-hex
        pubkey or 16-hex kid supplied out of band) must match. No published key raises `PrivateModeUnavailable` and
        nothing is sent to the endpoint.
        """
        enabled = self.private_mode if private_mode is None else private_mode
        if not isinstance(enabled, bool):
            raise ConfigurationError("private_mode must be a bool")
        if not enabled:
            if private_pin is not None:
                raise ConfigurationError("private_pin requires private_mode=True")
            return None
        self._require_replayable(kwargs)
        follow = kwargs.get("follow_redirects", httpx.USE_CLIENT_DEFAULT)
        if follow is httpx.USE_CLIENT_DEFAULT:
            follow = self._http.follow_redirects
        if follow:
            raise ConfigurationError(
                "Private 402 refuses follow_redirects=True: a redirect would resend the envelope, "
                "X-KasGate-Encrypted and PAYMENT-SIGNATURE to another origin"
            )
        upper = method.upper()
        if upper in UNSUPPORTED_METHODS:
            raise ConfigurationError(f"Private 402 cannot encrypt a {upper} request")
        built = {key: kwargs[key] for key in _BUILD_REQUEST_KWARGS if key in kwargs}
        request = self._http.build_request(method, url, **built)
        body = request.read()
        path = request.url.raw_path.decode("ascii")
        try:
            slug = slug_of(path)
        except InvalidChallengeError as exc:
            raise PrivateModeUnavailable(
                f"Private 402 needs a /p/<slug> endpoint; {path!r} is not one, so nothing was sent"
            ) from exc
        try:
            pin = (
                normalize_pin(private_pin)
                if private_pin is not None
                else self.private_pins.get(slug)
            )
        except ValueError as exc:
            raise ConfigurationError(f"private_pin: {exc}") from exc
        origin = self._origin(request.url)
        info = await self._resolve_private402(origin, slug, pin)
        rest = {
            key: value
            for key, value in kwargs.items()
            if key not in _PRIVATE_BODY_KWARGS
        }
        if "headers" in rest:
            headers = httpx.Headers(rest["headers"])
            for name in ("content-type", "content-length"):
                if name in headers:
                    del headers[name]
            rest["headers"] = headers
        return _PrivateCall(
            info=info,
            url=request.url,
            method=upper,
            target=normalize_request_target(path),
            message=InnerMessage(
                body=body, content_type=request.headers.get("content-type")
            ),
            cache_key=(origin, slug),
            kwargs=rest,
        )

    async def _resolve_private402(
        self, origin: str, slug: str, pin: str | None
    ) -> Private402Info:
        key = (origin, slug)
        info = self._private_keys.get(key)
        if info is None:
            info = merge_copies(await self._published_private402(origin, slug))
            if info is None:
                if pin is None or len(pin) != 64:
                    raise PrivateModeUnavailable(
                        f"endpoint {slug!r} publishes no private402 key; nothing was sent"
                    )
                info = Private402Info.from_pubkey(bytes.fromhex(pin))
        if pin is not None:
            check_pin(info, pin)
        self._private_keys[key] = info
        return info

    async def _published_private402(
        self, origin: str, slug: str
    ) -> list[tuple[str, Private402Info]]:
        """The `private402` copies in `GET /v1/catalog/{slug}` and the `/v1/directory` entry (never pays or signs)."""
        catalog, directory = await asyncio.gather(
            self._get_public_json(f"{origin}{CATALOG_PATH}/{quote(slug, safe='')}"),
            self._get_public_json(origin + DIRECTORY_PATH),
        )
        copies: list[tuple[str, Private402Info]] = []
        if (
            isinstance(catalog, Mapping)
            and catalog.get("slug") == slug
            and "private402" in catalog
        ):
            copies.append(
                ("catalog", parse_private402(catalog["private402"], source="catalog"))
            )
        entries = directory.get("endpoints") if isinstance(directory, Mapping) else None
        if isinstance(entries, list):
            for entry in entries:
                if (
                    isinstance(entry, Mapping)
                    and entry.get("slug") == slug
                    and "private402" in entry
                ):
                    copies.append(
                        (
                            "directory",
                            parse_private402(entry["private402"], source="directory"),
                        )
                    )
        return copies

    async def _get_public_json(self, url: str) -> Any:
        try:
            response = await self._http.get(url, timeout=CATALOG_TIMEOUT_SECONDS)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def _check_402_copies(
        self, response: httpx.Response, private: _PrivateCall
    ) -> None:
        """Every `private402` copy on a 402 (PAYMENT-REQUIRED, body `extensions`) must equal the key in use."""
        copies: list[tuple[str, Private402Info]] = [("the resolved key", private.info)]
        raw = response.headers.get(HEADER_PAYMENT_REQUIRED)
        if raw is not None:
            try:
                decoded: Any = json.loads(decode_header_bytes(raw))
            except ValueError:
                decoded = None  # decode_challenge reports an undecodable header
            found = _private402_in_extensions(decoded)
            if found is not None:
                copies.append(
                    (
                        "PAYMENT-REQUIRED",
                        parse_private402(found[0], source="PAYMENT-REQUIRED"),
                    )
                )
        try:
            body: Any = response.json()
        except ValueError:
            body = None
        found = _private402_in_extensions(body)
        if found is not None:
            copies.append(
                ("the 402 body", parse_private402(found[0], source="the 402 body"))
            )
        try:
            merge_copies(copies)
        except PrivateKeyMismatch:
            self._private_keys.pop(private.cache_key, None)
            raise

    def _assert_local_per_call_cap(self, amount_sompi: int) -> None:
        if self.max_per_call_sompi is not None and amount_sompi > self.max_per_call_sompi:
            raise LocalSpendCapError(
                cap_kind="max_per_call",
                amount_sompi=amount_sompi,
                cap_sompi=self.max_per_call_sompi,
            )

    def _reserve_local_daily_spend(
        self, amount_sompi: int, *, slug: str, rail: str
    ) -> SpendReservation | None:
        """Reserve daily spend BEFORE signing; raises LocalSpendCapError (daily_limit) when over."""
        if self.daily_limit_sompi is None or self.spend_ledger is None:
            return None
        return self.spend_ledger.reserve_spend(
            amount_sompi=amount_sompi,
            daily_limit_sompi=self.daily_limit_sompi,
            slug=slug,
            rail=rail,
        )

    def _release_local_reservation(self, reservation: SpendReservation | None) -> None:
        if self.spend_ledger is not None:
            self.spend_ledger.release_reservation(reservation)

    def _finalize_local_reservation(
        self, reservation: SpendReservation | None, reference: str | None
    ) -> None:
        if self.spend_ledger is not None:
            self.spend_ledger.finalize_reservation(reservation, reference)

    @staticmethod
    def _slug_from_url(url: str | httpx.URL) -> str:
        try:
            return slug_of(httpx.URL(str(url)).raw_path.decode("ascii"))
        except (httpx.InvalidURL, InvalidChallengeError, ValueError, UnicodeDecodeError):
            return "unknown"

    def _with_agent_budget_key_header(
        self, url: str | httpx.URL, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        if self._agent_budget_key is None or not should_attach_agent_budget_key(
            url, self._agent_budget_key_gateway_origin
        ):
            return kwargs
        headers = httpx.Headers(kwargs.get("headers") or {})
        headers[HEADER_AGENT_BUDGET_KEY] = self._agent_budget_key
        # Never follow a redirect while carrying the agent budget key: it could be re-sent to another origin.
        return {**kwargs, "headers": headers, "follow_redirects": False}

    async def _send(
        self,
        method: str,
        url: str | httpx.URL,
        kwargs: dict[str, Any],
        private: _PrivateCall | None,
    ) -> httpx.Response:
        send_kwargs = self._with_agent_budget_key_header(url, kwargs)
        if private is None:
            return await self._http.request(method, url, **send_kwargs)
        sealed_kwargs, sealed = private.seal(send_kwargs)
        sealed_kwargs = self._with_agent_budget_key_header(url, sealed_kwargs)
        response = await self._http.request(method, url, **sealed_kwargs)
        response.extensions[_SEALED_EXTENSION] = sealed
        return response

    def _open_private(
        self, response: httpx.Response, private: _PrivateCall
    ) -> httpx.Response:
        """Open the response; an error raised for a paid send (PAYMENT-SIGNATURE or a prepaid debit) is marked as in
        flight, so a budget caller sees `settlement_of` None (maybe) when no receipt header proves it settled."""
        try:
            return self._open_private_response(response, private)
        except Exception as exc:
            try:
                headers = response.request.headers
            except (
                RuntimeError
            ):  # pragma: no cover - a response that was not produced by a request
                raise exc from None
            if HEADER_PAYMENT_SIGNATURE in headers or HEADER_PREPAID_DEBIT in headers:
                mark_payment_in_flight(exc)
            raise

    def _open_private_response(
        self, response: httpx.Response, private: _PrivateCall
    ) -> httpx.Response:
        """CONTRACTS fail-closed: a non-402 answer to an encrypted request must be a valid encrypted response.

        Receipts and `X-KasGate-Response-Hash` were already checked over the envelope bytes as received. The
        returned response carries the decrypted body and `private_call_of(response)` keeps the envelopes.
        """
        sealed = response.extensions.pop(_SEALED_EXTENSION, None)
        status = response.status_code
        if status == 402:
            self._check_402_copies(response, private)
            return response  # 402 responses are never encrypted
        if not isinstance(sealed, SealedRequest):
            raise PrivateResponseInvalid(
                status,
                None,
                "the response does not answer an encrypted request",
                settled=carries_settlement_receipt(response),
            )
        if not header_is_encrypted(response.headers.get_list(HEADER_ENCRYPTED)):
            self._private_keys.pop(private.cache_key, None)
            raise PrivateResponseInvalid(
                status,
                _plain_error_code(response),
                "a non-402 response to an encrypted request is not encrypted; its body is not returned",
                settled=carries_settlement_receipt(response),
            )
        try:
            message = open_response(sealed, status, response.content)
        except PrivateEnvelopeInvalid as exc:
            self._private_keys.pop(private.cache_key, None)
            raise PrivateResponseInvalid(
                status, None, str(exc), settled=carries_settlement_receipt(response)
            ) from None
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() not in _DECRYPTED_DROPPED_HEADERS
        ]
        if message.content_type is not None:
            headers.append(("content-type", message.content_type))
        extensions = dict(response.extensions)
        extensions[PRIVATE_EXTENSION] = PrivateCallInfo(
            kid=sealed.kid,
            pubkey=private.info.pubkey,
            method=sealed.method,
            target=sealed.target,
            status=status,
            request_envelope=sealed.envelope,
            response_envelope=response.content,
            upstream_status=message.upstream_status,
            content_type=message.content_type,
        )
        decrypted = httpx.Response(
            status,
            headers=headers,
            content=message.body,
            request=response.request,
            extensions=extensions,
        )
        decrypted.read()
        return decrypted

    # ------------------------------------------------------------------ internals

    def _effective_cap(self, per_call_kas: Decimal | str | float | None) -> int:
        if per_call_kas is None:
            return self.max_price_sompi
        try:
            per_call = kas_to_sompi(per_call_kas)
        except ValueError as exc:
            raise ConfigurationError(f"invalid max_price_kas: {exc}") from exc
        return min(per_call, self.max_price_sompi)

    @staticmethod
    def _require_replayable(kwargs: dict[str, Any]) -> None:
        content = kwargs.get("content")
        if content is not None and not isinstance(content, (bytes, str)):
            raise ConfigurationError(
                "request content must be bytes or str so it can be replayed after payment"
            )
        if kwargs.get("files") is not None:
            raise ConfigurationError(
                "multipart file uploads cannot be replayed after payment"
            )

    def _build(
        self,
        challenge: PaymentRequired,
        entries: list[dict[str, Any]],
        merchant: int,
        fee: int,
        floor: int,
    ) -> BuiltPayment:
        return build_payment_transaction(
            private_key=self._private_key,
            network=self.network,
            utxo_entries=entries,
            pay_to=challenge.payTo,
            fee_to=challenge.platformFee.feeTo,
            merchant_sompi=merchant,
            fee_sompi=fee,
            max_network_fee_sompi=self.max_network_fee_sompi,
            payload=payment_payload(challenge.nonce),
            min_output_sompi=floor,
        )

    def _payer_proof(self, nonce: str, tx_id: str) -> str:
        """Schnorr proof that the payer key (not a mempool observer) presents this tx for this challenge (v2.6)."""
        message = payer_proof_message(nonce, tx_id)
        proof = kaspa.sign_message(message, self._private_key)
        if not kaspa.verify_message(
            message,
            proof,
            kaspa.PublicKey(
                self._private_key.to_public_key().to_x_only_public_key().to_string()
            ),
        ):
            raise TransactionBuildError(
                "the payer proof does not verify against the payer key"
            )
        return proof

    def _signature_header(self, built: BuiltPayment, nonce: str) -> str:
        if len(built.raw_tx) > GATEWAY_MAX_RAW_TX_CHARS:
            raise TransactionBuildError(
                "rawTx exceeds the gateway limit; consolidate the wallet's UTXOs"
            )
        header = PaymentSignature(
            txId=built.tx_id,
            rawTx=built.raw_tx,
            payerAddress=built.payer_address,
            nonce=nonce,
            payerProof=self._payer_proof(nonce, built.tx_id),
        ).to_header()
        if len(header) > self.max_signature_header_bytes:
            raise TransactionBuildError(
                f"PAYMENT-SIGNATURE is {len(header)} bytes (limit {self.max_signature_header_bytes}); "
                "consolidate the wallet's UTXOs"
            )
        return header

    def _paid_retry_timeout(self, requested: object = ...) -> httpx.Timeout:
        """Read timeout for the request that carries PAYMENT-SIGNATURE: settle + upstream, plus margin."""
        if requested is ...:
            timeout = self._http.timeout
        elif isinstance(requested, httpx.Timeout):
            timeout = requested
        elif requested is None or isinstance(requested, (int, float)):
            timeout = httpx.Timeout(None if requested is None else float(requested))
        else:
            timeout = httpx.Timeout(5.0)
        return httpx.Timeout(
            connect=timeout.connect,
            read=self.paid_read_timeout_seconds,
            write=timeout.write,
            pool=timeout.pool,
        )

    _SIGNED_REQUEST_AMBIGUOUS = (
        httpx.TimeoutException,
        httpx.ConnectError,
        httpx.RemoteProtocolError,
        httpx.WriteError,
        httpx.ReadError,
        httpx.CloseError,
    )

    def _unknown_after_signed(self, built: BuiltPayment, exc: BaseException) -> None:
        """Quarantine and raise when a signed request may already have left this process."""
        self._ledger.quarantine(built)
        raise PaymentStatusUnknownError.after_signed_request(built.tx_id) from exc

    async def _pay_and_retry(
        self,
        method: str,
        url: str | httpx.URL,
        kwargs: dict[str, Any],
        challenge: PaymentRequired,
        merchant: int,
        fee: int,
        floor: int,
        private: _PrivateCall | None = None,
    ) -> httpx.Response:
        amount = challenge.total_sompi
        self._assert_local_per_call_cap(amount)
        local_reservation = self._reserve_local_daily_spend(
            amount, slug=self._slug_from_url(url), rail="x402"
        )
        try:
            confirmed = await self._utxo_provider(self.address)
            entries = self._ledger.available(confirmed)
            built = self._build(challenge, entries, merchant, fee, floor)
            header = self._signature_header(built, challenge.nonce)
        except BaseException:
            # Nothing signed was sent yet: release the reservation.
            self._release_local_reservation(local_reservation)
            raise

        headers = httpx.Headers(kwargs.get("headers") or {})
        headers[HEADER_PAYMENT_SIGNATURE] = header
        retry_kwargs = {**kwargs, "headers": headers}
        retry_kwargs["timeout"] = self._paid_retry_timeout(
            retry_kwargs.pop("timeout", ...)
        )
        try:
            response = await self._send(method, url, retry_kwargs, private)
            if self._is_node_unavailable(response):
                # The gateway released its replay lock and did not settle: resending the SAME signature is safe.
                await asyncio.sleep(self._retry_delay(response))
                response = await self._send(method, url, retry_kwargs, private)
            for _ in range(
                self.max_redeliveries if method.upper() in _IDEMPOTENT_METHODS else 0
            ):
                if not self._is_upstream_failure(response):
                    break
                await asyncio.sleep(self._retry_delay(response))
                again = await self._send(method, url, retry_kwargs, private)
                if again.status_code in (402, 409):
                    break  # redelivery window or attempts exhausted: keep the original upstream failure
                response = again
        except self._SIGNED_REQUEST_AMBIGUOUS as exc:
            self._unknown_after_signed(built, exc)
        except BaseException as exc:
            # Includes cancellation and transport errors that are not in _SIGNED_REQUEST_AMBIGUOUS: the signed
            # payment may already have been sent, so budget callers must not release their reservation.
            self._ledger.quarantine(built)
            mark_payment_in_flight(exc)
            raise
        # The signed payment was sent: keep the reservation even when the answer carries no receipt
        # (payment_in_flight included) so the daily cap cannot be bypassed.
        self._finalize_local_reservation(local_reservation, built.tx_id)
        response = self._finish(response, built, challenge)
        await self._enforce_delivery_receipt(response, txid=built.tx_id)
        return response

    @staticmethod
    def _is_node_unavailable(response: httpx.Response) -> bool:
        """503 rpc_unavailable. The current gateway emits code `tx_rejected` plus Retry-After for this case."""
        if (
            response.status_code != 503
            or response.headers.get(HEADER_PAYMENT_RESPONSE) is not None
        ):
            return False
        code, _ = error_details(response)
        return code == "rpc_unavailable" or (
            code == "tx_rejected" and "retry-after" in response.headers
        )

    @staticmethod
    def _is_upstream_failure(response: httpx.Response) -> bool:
        """The payment settled but the upstream answered 5xx: the gateway allows re-forwarding the same tx."""
        status = response.status_code
        return status in (500, 502, 504) or (
            status == 503 and response.headers.get(HEADER_PAYMENT_RESPONSE) is not None
        )

    def _retry_delay(self, response: httpx.Response) -> float:
        if self.unavailable_retry_delay is not None:
            return self.unavailable_retry_delay
        try:
            return max(
                0.0,
                min(
                    float(response.headers.get("retry-after", "1")),
                    MAX_RETRY_AFTER_SECONDS,
                ),
            )
        except ValueError:
            return 1.0

    def _delivery_pubkey(self) -> str | list[Any]:
        if self.receipt_signing_pubkeys:
            return self.receipt_signing_pubkeys
        if self.receipt_signing_pubkey:
            return self.receipt_signing_pubkey
        raise ConfigurationError(
            "verify_receipt=True requires receipt_signing_pubkey or receipt_signing_pubkeys"
        )

    def _receipt_from_payment_header(
        self, response: httpx.Response
    ) -> DeliveryReceipt | None:
        raw = response.headers.get(HEADER_PAYMENT_RESPONSE)
        if raw is None:
            return None
        try:
            parsed = PaymentResponse.from_header(raw)
        except ValueError:
            return None
        nest = (
            None
            if parsed.extensions is None or parsed.extensions.kasgate is None
            else parsed.extensions.kasgate.receipt
        )
        return nest

    def _receipt_from_prepaid_header(
        self, nested: DeliveryReceipt | None
    ) -> DeliveryReceipt | None:
        return nested

    def _receipt_from_trailer(
        self, response: httpx.Response
    ) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
        trailers = response.extensions.get("http_trailers") or response.extensions.get(
            "trailers"
        )
        trailer_raw = None
        if isinstance(trailers, httpx.Headers):
            trailer_raw = trailers.get(HEADER_RECEIPT)
        elif isinstance(trailers, Mapping):
            trailer_raw = trailers.get(HEADER_RECEIPT) or trailers.get(
                HEADER_RECEIPT.lower()
            )
        header_raw = response.headers.get(HEADER_RECEIPT)
        return pick_header_or_trailer_receipt(
            parse_x_kasgate_receipt_header(header_raw),
            parse_x_kasgate_receipt_header(trailer_raw),
        )

    async def _lookup_delivery_receipt(
        self, response: httpx.Response, txid: str
    ) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
        origin = self._origin(httpx.URL(str(response.url))) if response.url else None
        if origin is None:
            request = response.request
            origin = self._origin(request.url) if request is not None else None
        if not origin:
            return None
        from urllib.parse import quote

        path = f"{RECEIPTS_PATH}/{quote(txid, safe='')}"
        try:
            looked = await self._http.get(origin + path)
        except httpx.HTTPError as exc:
            raise ReceiptInvalid(f"receipt lookup failed: {exc}") from exc
        if looked.status_code == 404:
            return None
        if looked.status_code != 200:
            raise ReceiptInvalid(
                f"receipt lookup failed with HTTP {looked.status_code}"
            )
        try:
            return parse_delivery_receipt(looked.content)
        except ReceiptInvalid:
            raise
        except Exception as exc:
            raise ReceiptInvalid(
                f"receipt lookup body cannot be decoded: {exc}"
            ) from exc

    async def _enforce_delivery_receipt(
        self,
        response: httpx.Response,
        *,
        txid: str,
        nested: DeliveryReceipt | None = None,
    ) -> None:
        """When verify_receipt is set, require a valid kasgate-receipt-v1 (header, trailer, or GET fallback).

        Runs only after the payment was accepted (or the tx was quarantined), so a failure here carries
        `settled`: True with a settlement receipt header, None (maybe) without one. A cancellation or transport error
        during the GET fallback is marked as in flight for the same reason.
        """
        if not self.verify_receipt:
            return
        try:
            await self._check_delivery_receipt(response, txid=txid, nested=nested)
        except (ReceiptInvalid, ReceiptMissing) as exc:
            exc.settled = maybe_settled(response)
            raise
        except BaseException as exc:
            mark_payment_in_flight(exc)
            raise

    async def _check_delivery_receipt(
        self,
        response: httpx.Response,
        *,
        txid: str,
        nested: DeliveryReceipt | None = None,
    ) -> None:
        receipt: DeliveryReceipt | ChannelDeliveryReceipt | None = (
            nested
            if nested is not None
            else self._receipt_from_payment_header(response)
        )
        if receipt is None:
            receipt = self._receipt_from_trailer(response)
        if receipt is None:
            receipt = await self._lookup_delivery_receipt(response, txid)
        if receipt is None:
            raise ReceiptMissing(
                f"kasgate-receipt-v1 is missing from the header, trailer, and GET {RECEIPTS_PATH}/{{txid}}"
            )
        if isinstance(receipt, ChannelDeliveryReceipt):
            raise ReceiptInvalid(
                "channel-paid receipt is not valid for an on-chain or prepaid call"
            )
        verify_receipt(
            receipt, response.content, self._delivery_pubkey(), network=self.network
        )

    def _settlement_hash(
        self, response: httpx.Response
    ) -> tuple[str, str | None, bool | None]:
        """SHA-256 of the raw body bytes and the optional X-KasGate-Response-Hash header.

        `response_hash_match` is True/False when the header is present (compared case-sensitively to the
        lowercase hex digest) and None when the header is absent. With `verify_response_hash`, a present
        header that is not 64 lowercase hex or that does not equal the digest raises ResponseHashMismatchError.
        """
        digest = hashlib.sha256(response.content).hexdigest()
        header = response.headers.get(HEADER_RESPONSE_HASH)
        match: bool | None = None if header is None else header == digest
        if self.verify_response_hash and header is not None:
            if re.fullmatch(r"[0-9a-f]{64}", header) is None or header != digest:
                raise ResponseHashMismatchError(
                    digest, header, settled=carries_settlement_receipt(response)
                )
        return digest, header, match

    def _finish(
        self, response: httpx.Response, built: BuiltPayment, challenge: PaymentRequired
    ) -> httpx.Response:
        raw_receipt = response.headers.get(HEADER_PAYMENT_RESPONSE)
        status = response.status_code

        if status == 409:
            # The gateway checks buyer price pins before settlement, so a paid retry can be refused with
            # 409 price_drift_exceeded while nothing was spent: surface the drift error and never quarantine.
            self._raise_if_price_drift_409(response)
            # A fresh txId can only be "replayed" if someone else presented our tx first, so assume it was submitted.
            self._ledger.quarantine(built)
            code, message = error_details(response)
            raise PaymentReplayedError(
                status, code, message, response, payment_in_flight=True
            )
        if status == 503 and raw_receipt is None:
            self._ledger.quarantine(built)
            code, message = error_details(response)
            raise PaymentRejectedError(
                status, code, message, response, payment_in_flight=True
            )
        if status == 402:
            code, message = error_details(response)
            if carries_settlement_receipt(response):
                # PAYMENT-RESPONSE, X-KasGate-Receipt or X-KasGate-Prepaid-Receipt means the payment settled (the
                # gateway strips copies an upstream plants): never re-challenge, that would pay a second time.
                self._ledger.quarantine(built)
                raise PaymentRejectedError(status, code, message, response)
            if code == "payment_expired":
                # The gateway resolves the nonce before verifying or broadcasting anything: nothing was spent.
                raise PaymentExpiredError(status, code, message, response)
            if code == "tx_rejected":
                self._ledger.quarantine(built)
            raise PaymentRejectedError(
                status, code, message, response, payment_in_flight=code == "tx_rejected"
            )

        if raw_receipt is None:
            self._ledger.quarantine(built)
            if 200 <= status < 300:
                raise PaymentReceiptError(
                    "paid request succeeded but the response carries no PAYMENT-RESPONSE header",
                    response,
                    built.tx_id,
                    payment_in_flight=True,
                )
            # A non-2xx answer (not 402, 409 or 503) without a receipt: the tx is quarantined, the funds may be spent.
            response.extensions[PAYMENT_IN_FLIGHT_EXTENSION] = True
            return response

        try:
            parsed = PaymentResponse.from_header(raw_receipt)
        except ValueError as exc:
            self._ledger.quarantine(built)
            raise PaymentReceiptError(
                f"PAYMENT-RESPONSE cannot be decoded: {exc}",
                response,
                built.tx_id,
                payment_in_flight=True,
            ) from exc
        if parsed.txId != built.tx_id or parsed.network != self.network:
            self._ledger.quarantine(built)
            raise PaymentReceiptError(
                f"PAYMENT-RESPONSE settles txId {parsed.txId} on {parsed.network}; expected {built.tx_id} "
                f"on {self.network}",
                response,
                built.tx_id,
                payment_in_flight=True,
            )

        self._ledger.mark_spent(built)
        digest, header, match = self._settlement_hash(response)
        response.extensions[RECEIPT_EXTENSION] = PaymentReceipt(
            tx_id=built.tx_id,
            network=parsed.network,
            payer_address=built.payer_address,
            pay_to=challenge.payTo,
            fee_to=challenge.platformFee.feeTo,
            amount_sompi=challenge.total_sompi,
            merchant_sompi=built.merchant_sompi,
            fee_sompi=built.fee_sompi,
            network_fee_sompi=built.network_fee_sompi,
            usd_value_at_settlement=parsed.usdValueAtSettlement,
            response_sha256=digest,
            response_hash_header=header,
            response_hash_match=match,
        )
        return response


def _private402_in_extensions(value: Any) -> tuple[Any] | None:
    """`extensions.kasgate.private402` of a decoded object, wrapped so a present `null` is still a (bad) copy."""
    if not isinstance(value, Mapping):
        return None
    extensions = value.get("extensions")
    kasgate = extensions.get("kasgate") if isinstance(extensions, Mapping) else None
    if isinstance(kasgate, Mapping) and "private402" in kasgate:
        return (kasgate["private402"],)
    return None


def _plain_error_code(response: httpx.Response) -> str | None:
    """The gateway error code of a plaintext error body, only when it looks like one (never other body text)."""
    code, _message = error_details(response)
    return code if code != "unknown" and _ERROR_CODE_RE.fullmatch(code) else None
