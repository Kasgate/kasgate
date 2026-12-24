"""GateKeeper smart router: pick the best paid 402 endpoint or KasRelay node for a request and pay for it.

Testnet-10 only. The router never moves coins itself: an injected PaymentTransport signs and sends, and an injected
SpendGuardProtocol holds the spend ledger. SpendGuardProtocol matches gatekeeper.spend_guard.SpendGuard exactly (sync
reserve / commit / release keyed by reservation_id), so the SQLite-backed guard plugs in with no adapter. The router
decides where and how to pay, enforces the per-call cap before every payment, and keeps every reservation balanced.

Selection
    Candidates on another network, unhealthy ones and ones whose cheapest usable payment mode is above the per-call
    cap are dropped first. The rest are ranked by (cheapest usable amount, latency, payment-channel availability,
    provider URL), so the order is total and deterministic.

Payment modes, in fallback order per candidate
    channel_voucher  a sub-cent RPC payment-channel voucher (channel_price_sompi if set, else price_sompi)
    prepaid          a signed debit from a prepaid balance (price_sompi)
    on_chain         a one-off on-chain payment (price_sompi)

Reservation lifecycle (one reservation per attempt)
    1. The amount is checked against the per-call cap and the circuit breaker, then
       reserve(amount_sompi, memo=...) is called; the memo names the purpose, payment mode and target. Any exception
       from reserve is a denial: nothing is sent and routing stops (fail closed).
    2. The transport is awaited.
    3. A 2xx response commits the reservation (actual_sompi and the transport's tx_id, if any) and becomes the
       RouteResult.
    4. PaymentNotSentError, or any other exception (cancellation included), releases the reservation.
       PaymentNotSentError moves on to the next payment mode or candidate; anything else is re-raised.
    5. PaymentSentError or a non-2xx response commits the reservation (the payment settled or may have been spent,
       and undercounting the cap is the unsafe direction) and routing stops without paying anyone else.

Transport contract: raise PaymentSentError whenever a payment may have been signed and broadcast and the delivery
failed. Every other exception must mean that nothing was signed or sent.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Final, Literal, Protocol, runtime_checkable
from urllib.parse import unquote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
)

from gatekeeper.covenants import (
    DIRECT_L1_CUTOFF_SOMPI,
    ComputeVoucherProof,
    CovenantError,
    CovenantPreflightError,
    CovenantVaultManager,
    StreamingVoucherProof,
)
from gatekeeper.price_pinning import (
    build_price_pin,
    enforce_price_pin,
)

__all__ = [
    "NETWORK",
    "PAYMENT_MODES",
    "Candidate",
    "PaymentMode",
    "PaymentNotSentError",
    "PaymentSentError",
    "PaymentTransport",
    "RouteError",
    "RouteRequest",
    "RouteResult",
    "SmartRouter",
    "SpendDeniedError",
    "SpendGuardProtocol",
    "SpendReservationProtocol",
    "TransportResponse",
    "rank_candidates",
    "validate_provider_url",
]

NETWORK: Final = "kaspa:testnet-10"
PaymentMode = Literal["covenant_streaming_vault", "covenant_compute_voucher", "channel_voucher", "prepaid", "on_chain"]
CandidateKind = Literal["paid_402", "kasrelay_node"]
NodeSyncStatus = Literal["Synced", "Syncing", "Down", "Unknown"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
PAYMENT_MODES: Final[tuple[PaymentMode, ...]] = (
    "covenant_streaming_vault",
    "covenant_compute_voucher",
    "channel_voucher",
    "prepaid",
    "on_chain",
)
_NON_COVENANT_FIRST_MODES: Final[tuple[PaymentMode, ...]] = (
    "channel_voucher",
    "prepaid",
    "on_chain",
    "covenant_streaming_vault",
    "covenant_compute_voucher",
)
DEFAULT_MAX_ATTEMPTS: Final = 6
DEFAULT_FAILURE_THRESHOLD: Final = 3
MAX_PURPOSE_CHARS: Final = 200
MAX_MEMO_CHARS: Final = 256  # gatekeeper.spend_guard.MAX_MEMO_LENGTH

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TX_ID_RE = _SHA256_RE
_BAD_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\#]")
_STRICT = ConfigDict(strict=True, extra="forbid", frozen=True)

Sompi = Annotated[StrictInt, Field(ge=0)]
PositiveSompi = Annotated[StrictInt, Field(gt=0)]
LatencyMs = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class RouteError(Exception):
    """No route could be paid for. code is a stable machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class SpendDeniedError(RouteError):
    """The per-call cap, the circuit breaker or the spend guard refused the payment before anything was sent."""


class PaymentNotSentError(Exception):
    """Raised by a transport when nothing was signed or broadcast (for example a closed channel or an empty prepaid
    balance). The reservation is released and the router falls back to the next payment mode or candidate."""


class PaymentSentError(Exception):
    """Raised by a transport when a payment settled or may have been sent but the delivery failed. The reservation is
    committed (with tx_id when the transport knows it) and routing stops, so the buyer never pays a second provider
    for the same request."""

    def __init__(self, message: str, *, tx_id: str | None = None) -> None:
        super().__init__(message)
        self.tx_id = tx_id if tx_id is not None and _TX_ID_RE.fullmatch(tx_id) else None


def validate_provider_url(url: str) -> str:
    """Accept an absolute http or https URL with a host and no credentials, query, fragment or whitespace."""
    if not isinstance(url, str) or not url or _BAD_CHARS.search(url):
        raise ValueError("provider_url must be an absolute http(s) URL")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        raise ValueError("provider_url scheme must be http or https")
    if not parts.hostname:
        raise ValueError("provider_url must name a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("provider_url must not carry credentials")
    if "?" in url or "#" in url:
        raise ValueError("provider_url must not carry a query or fragment")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("provider_url has an invalid port") from exc
    return url.rstrip("/")


def _validate_request_path(path: str) -> str:
    """A relative path below the provider URL: no scheme, host, traversal or control characters."""
    if "://" in path or path.startswith("//") or _BAD_PATH_CHARS.search(path):
        raise ValueError("path must be a relative URL path without scheme or host")
    raw_path, _, query = path.partition("?")
    segments = [segment for segment in raw_path.split("/") if segment]
    for segment in segments:
        decoded = unquote(unquote(segment))
        if decoded in {".", ".."} or "/" in decoded or "\\" in decoded or "\x00" in decoded:
            raise ValueError("path traversal segments are not allowed")
    cleaned = "/".join(segments)
    return f"{cleaned}?{query}" if query else cleaned


class Candidate(BaseModel):
    """One paid 402 endpoint or KasRelay node the router may use."""

    model_config = _STRICT

    provider_url: StrictStr
    kind: CandidateKind
    network: StrictStr = NETWORK
    healthy: StrictBool
    price_sompi: PositiveSompi
    channel_price_sompi: PositiveSompi | None = None
    latency_ms: LatencyMs
    covenant_streaming_vault_available: StrictBool = False
    covenant_compute_voucher_available: StrictBool = False
    covenant_price_sompi: PositiveSompi | None = None
    covenant_vault_id: StrictStr | None = None
    channel_available: StrictBool = False
    prepaid_available: StrictBool = False
    on_chain_available: StrictBool = True
    slug: StrictStr | None = None
    sync_status: NodeSyncStatus | None = None
    uptime_24h: float | None = Field(default=None, ge=0.0, le=1.0)
    reputation_score: float | None = Field(default=None, ge=0.0, le=100.0)

    @field_validator("uptime_24h", "reputation_score")
    @classmethod
    def _finite_metric(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("metric must be a finite number")
        return float(value)

    @field_validator("provider_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_provider_url(value)

    def amount_for(self, mode: PaymentMode) -> int:
        """What one call costs in this payment mode."""
        if mode in ("covenant_streaming_vault", "covenant_compute_voucher") and self.covenant_price_sompi is not None:
            return self.covenant_price_sompi
        if mode == "channel_voucher" and self.channel_price_sompi is not None:
            return self.channel_price_sompi
        return self.price_sompi

    def modes(self) -> tuple[PaymentMode, ...]:
        """The payment modes this candidate offers, in fallback order."""
        offered: dict[PaymentMode, bool] = {
            "covenant_streaming_vault": self.covenant_streaming_vault_available,
            "covenant_compute_voucher": self.covenant_compute_voucher_available,
            "channel_voucher": self.channel_available,
            "prepaid": self.prepaid_available,
            "on_chain": self.on_chain_available,
        }
        return tuple(mode for mode in PAYMENT_MODES if offered[mode])

    def modes_for_request(
        self,
        request: RouteRequest,
        *,
        direct_l1_cutoff_sompi: int = DIRECT_L1_CUTOFF_SOMPI,
    ) -> tuple[PaymentMode, ...]:
        """Select mode order: covenant vault/voucher first below direct-L1 cut-off or when prefer_vault is True."""
        offered: dict[PaymentMode, bool] = {
            "covenant_streaming_vault": self.covenant_streaming_vault_available,
            "covenant_compute_voucher": self.covenant_compute_voucher_available,
            "channel_voucher": self.channel_available,
            "prepaid": self.prepaid_available,
            "on_chain": self.on_chain_available,
        }
        use_covenant_first = (
            request.prefer_vault or request.vault_id is not None or self.price_sompi < direct_l1_cutoff_sompi
        )
        order = PAYMENT_MODES if use_covenant_first else _NON_COVENANT_FIRST_MODES
        return tuple(mode for mode in order if offered[mode])


class RouteRequest(BaseModel):
    """The call to route. max_spend_sompi can only lower the router's per-call cap, never raise it."""

    model_config = _STRICT

    method: HttpMethod = "GET"
    path: StrictStr = ""
    body: StrictStr | None = None
    purpose: Annotated[StrictStr, Field(min_length=1, max_length=MAX_PURPOSE_CHARS)] = "gatekeeper_route"
    max_spend_sompi: PositiveSompi | None = None
    prefer_vault: StrictBool = False
    vault_id: StrictStr | None = None
    session_cap_sompi: PositiveSompi | None = None
    expected_price_sompi: PositiveSompi | None = None
    max_drift_bps: Annotated[StrictInt, Field(ge=0, le=100_000)] | None = None
    max_price_sompi: PositiveSompi | None = None

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return _validate_request_path(value.strip())

    @field_validator("body")
    @classmethod
    def _body(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and info.data.get("method") == "GET":
            raise ValueError("a GET request cannot carry a body")
        return value


class TransportResponse(BaseModel):
    """What a transport got back from the provider after paying."""

    model_config = _STRICT

    status_code: Annotated[StrictInt, Field(ge=100, le=599)]
    body: bytes
    content_type: StrictStr = ""
    tx_id: StrictStr | None = None
    covenant_voucher: StreamingVoucherProof | None = None
    compute_voucher: ComputeVoucherProof | None = None
    compute_scope_sha256: StrictStr | None = None

    @field_validator("tx_id")
    @classmethod
    def _tx_id(cls, value: str | None) -> str | None:
        if value is not None and not _TX_ID_RE.fullmatch(value):
            raise ValueError("tx_id must be 64 lowercase hex characters")
        return value


class RouteResult(BaseModel):
    """The paid, delivered response and how it was paid."""

    model_config = _STRICT

    provider_url: StrictStr
    payment_mode: PaymentMode
    amount_sompi: Sompi
    latency_ms: LatencyMs
    response_sha256: StrictStr
    data: Any
    covenant_vault_id: StrictStr | None = None
    covenant_sequence: Annotated[StrictInt, Field(ge=1)] | None = None
    covenant_cumulative_settled_sompi: Sompi | None = None

    @field_validator("provider_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_provider_url(value)

    @field_validator("response_sha256")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _SHA256_RE.fullmatch(value):
            raise ValueError("response_sha256 must be 64 lowercase hex characters")
        return value


@runtime_checkable
class SpendReservationProtocol(Protocol):
    """What reserve returns: gatekeeper.spend_guard.SpendReservation satisfies it."""

    @property
    def reservation_id(self) -> str: ...


@runtime_checkable
class SpendGuardProtocol(Protocol):
    """The spend ledger the router reserves against; gatekeeper.spend_guard.SpendGuard satisfies it as is.

    The methods are synchronous (the guard is an atomic SQLite ledger). reserve raises to deny the spend (for example
    SpendCapExceededError). The router passes each reservation_id to exactly one of commit or release, once.
    """

    def reserve(self, amount_sompi: int, *, memo: str = "") -> SpendReservationProtocol: ...

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object: ...

    def release(self, reservation_id: str) -> None: ...


@runtime_checkable
class PaymentTransport(Protocol):
    """Signs, pays and sends one request to one provider in one payment mode (see the module docstring)."""

    async def send(
        self, candidate: Candidate, mode: PaymentMode, amount_sompi: int, request: RouteRequest
    ) -> TransportResponse: ...


def _cheapest_amount(candidate: Candidate, cap: int) -> int | None:
    affordable = [candidate.amount_for(mode) for mode in candidate.modes() if candidate.amount_for(mode) <= cap]
    return min(affordable) if affordable else None


def rank_candidates(candidates: Sequence[Candidate], cap_sompi: int) -> list[Candidate]:
    """Healthy testnet-10 candidates with at least one payment mode within cap_sompi, best first."""
    scored: list[tuple[int, float, int, str, Candidate]] = []
    for candidate in candidates:
        if candidate.network != NETWORK or not candidate.healthy:
            continue
        cheapest = _cheapest_amount(candidate, cap_sompi)
        if cheapest is None:
            continue
        channel_rank = 0 if (candidate.covenant_streaming_vault_available or candidate.channel_available) else 1
        scored.append((cheapest, candidate.latency_ms, channel_rank, candidate.provider_url, candidate))
    scored.sort(key=lambda item: item[:4])
    return [item[4] for item in scored]


def _parse_data(response: TransportResponse) -> Any:
    if "json" in response.content_type.lower():
        try:
            return json.loads(response.body)
        except ValueError:
            pass
    return response.body.decode("utf-8", errors="replace")


def _strict_positive_int(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


class SmartRouter:
    """Route one request to the best candidate under a per-call cap, a circuit breaker and a spend guard."""

    def __init__(
        self,
        spend_guard: SpendGuardProtocol,
        transport: PaymentTransport,
        *,
        max_spend_per_call_sompi: int,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        clock: Callable[[], float] = time.perf_counter,
        covenant_manager: CovenantVaultManager | None = None,
        direct_l1_cutoff_sompi: int = DIRECT_L1_CUTOFF_SOMPI,
    ) -> None:
        if not isinstance(spend_guard, SpendGuardProtocol):
            raise TypeError("spend_guard must implement SpendGuardProtocol")
        if not isinstance(transport, PaymentTransport):
            raise TypeError("transport must implement PaymentTransport")
        if covenant_manager is not None and not isinstance(covenant_manager, CovenantVaultManager):
            raise TypeError("covenant_manager must be a CovenantVaultManager")
        self._guard = spend_guard
        self._transport = transport
        self._cap = _strict_positive_int(max_spend_per_call_sompi, "max_spend_per_call_sompi")
        self._max_attempts = _strict_positive_int(max_attempts, "max_attempts")
        self._failure_threshold = _strict_positive_int(failure_threshold, "failure_threshold")
        self._clock = clock
        self._covenant_manager = covenant_manager
        self._direct_l1_cutoff = _strict_positive_int(direct_l1_cutoff_sompi, "direct_l1_cutoff_sompi")
        self._failures = 0

    @property
    def circuit_open(self) -> bool:
        """True after failure_threshold consecutive paid-but-undelivered calls; every payment is then refused."""
        return self._failures >= self._failure_threshold

    def reset_circuit(self) -> None:
        self._failures = 0

    def effective_cap(self, request: RouteRequest) -> int:
        if request.max_spend_sompi is None:
            return self._cap
        return min(self._cap, request.max_spend_sompi)

    async def route(self, request: RouteRequest, candidates: Sequence[Candidate]) -> RouteResult:
        """Pay the best candidate for request and return its delivered response (see the module docstring)."""
        if not isinstance(request, RouteRequest):
            raise TypeError("request must be a RouteRequest")
        if any(not isinstance(candidate, Candidate) for candidate in candidates):
            raise TypeError("candidates must be Candidate instances")
        if not candidates:
            raise RouteError("no_candidates", "no candidates were offered")
        if self.circuit_open:
            raise SpendDeniedError("circuit_open", "too many paid calls failed in a row; reset the circuit first")
        pin = build_price_pin(
            expected_price_sompi=request.expected_price_sompi,
            max_drift_bps=request.max_drift_bps,
            max_price_sompi=request.max_price_sompi,
        )
        cap = self.effective_cap(request)
        on_network = [candidate for candidate in candidates if candidate.network == NETWORK]
        if not on_network:
            raise RouteError("wrong_network", f"no candidate is on {NETWORK}")
        if not any(candidate.healthy for candidate in on_network):
            raise RouteError("no_healthy_candidates", "every candidate is unhealthy")
        ranked = rank_candidates(on_network, cap)
        if not ranked:
            raise RouteError("over_cap", f"every healthy candidate costs more than the per-call cap of {cap} sompi")
        if pin is not None:
            cheapest_quoted = min(
                candidate.amount_for(mode)
                for candidate in ranked
                for mode in candidate.modes_for_request(request, direct_l1_cutoff_sompi=self._direct_l1_cutoff)
            )
            enforce_price_pin(pin, cheapest_quoted)
            cap = min(cap, pin.max_allowed_price_sompi())

        attempts = 0
        for candidate in ranked:
            for mode in candidate.modes_for_request(request, direct_l1_cutoff_sompi=self._direct_l1_cutoff):
                amount = candidate.amount_for(mode)
                if amount > cap:
                    continue
                if attempts >= self._max_attempts:
                    raise RouteError("attempts_exhausted", f"stopped after {attempts} attempts")
                attempts += 1
                result = await self._attempt(request, candidate, mode, amount, cap)
                if result is not None:
                    return result
        raise RouteError("all_attempts_failed", "no candidate accepted a payment")

    async def _attempt(
        self, request: RouteRequest, candidate: Candidate, mode: PaymentMode, amount: int, cap: int
    ) -> RouteResult | None:
        """One paid attempt. Returns None when nothing was sent and the next option may be tried."""
        if self.circuit_open:
            raise SpendDeniedError("circuit_open", "too many paid calls failed in a row; reset the circuit first")
        if amount > cap:
            raise SpendDeniedError("over_cap", f"{amount} sompi exceeds the per-call cap of {cap} sompi")
        memo = f"{request.purpose} {mode} {candidate.provider_url}"[:MAX_MEMO_CHARS]
        try:
            reservation = self._guard.reserve(amount, memo=memo)
            reservation_id = reservation.reservation_id
        except Exception as exc:
            raise SpendDeniedError("spend_guard_denied", f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(reservation_id, str) or not reservation_id:
            raise SpendDeniedError("spend_guard_denied", "the spend guard returned no reservation_id")

        resolved_vault_id: str | None = None
        if mode == "covenant_streaming_vault" and self._covenant_manager is not None:
            resolved_vault_id = request.vault_id or candidate.covenant_vault_id
            if not resolved_vault_id:
                self._guard.release(reservation_id)
                raise RouteError("missing_vault_id", "covenant_streaming_vault requires a vault_id")
            try:
                await self._covenant_manager.preflight_vault(
                    resolved_vault_id,
                    price_sompi=amount,
                    per_call_cap_sompi=cap,
                    session_cap_sompi=request.session_cap_sompi,
                )
            except CovenantPreflightError as exc:
                self._guard.release(reservation_id)
                raise RouteError(exc.code, exc.message) from exc

        # The guard calls are synchronous, so a cancellation cannot interrupt a commit or release half-way.
        started = self._clock()
        try:
            response = await self._transport.send(candidate, mode, amount, request)
        except PaymentNotSentError:
            self._guard.release(reservation_id)
            return None
        except PaymentSentError as exc:
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=exc.tx_id)
            self._failures += 1
            raise RouteError("delivery_failed", f"payment may have been sent: {exc}") from exc
        except BaseException:
            self._guard.release(reservation_id)
            raise
        elapsed = (self._clock() - started) * 1000.0
        latency_ms = elapsed if math.isfinite(elapsed) and elapsed > 0 else 0.0

        if not 200 <= response.status_code < 300:
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=response.tx_id)
            self._failures += 1
            raise RouteError("delivery_failed", f"provider answered {response.status_code} after payment")

        resp_sha256 = hashlib.sha256(response.body).hexdigest()
        cov_vault_id: str | None = None
        cov_seq: int | None = None
        cov_cumulative: int | None = None

        if mode == "covenant_streaming_vault" and self._covenant_manager is not None:
            if response.covenant_voucher is None or resolved_vault_id is None:
                self._guard.release(reservation_id)
                raise RouteError("missing_covenant_voucher", "transport did not return a signed streaming voucher")
            try:
                updated_vault = await self._covenant_manager.accept_streaming_voucher(
                    resolved_vault_id,
                    response.covenant_voucher,
                    price_sompi=amount,
                    expected_response_sha256=resp_sha256,
                    per_call_cap_sompi=cap,
                    session_cap_sompi=request.session_cap_sompi,
                )
            except CovenantError as exc:
                self._guard.release(reservation_id)
                raise RouteError(exc.code, exc.message) from exc
            cov_vault_id = updated_vault.vault_id
            cov_seq = updated_vault.sequence
            cov_cumulative = updated_vault.cumulative_settled_sompi
        elif mode == "covenant_compute_voucher" and self._covenant_manager is not None:
            if response.compute_voucher is None:
                self._guard.release(reservation_id)
                raise RouteError("missing_compute_voucher", "transport did not return a signed compute voucher")
            # The expected scope is derived strictly from the routed request; a transport-supplied
            # scope is never trusted (and, when present, must agree with the request-derived scope).
            expected_scope = hashlib.sha256(f"{candidate.provider_url}/{request.path}".encode()).hexdigest()
            if response.compute_scope_sha256 is not None and response.compute_scope_sha256 != expected_scope:
                self._guard.release(reservation_id)
                raise RouteError("scope_mismatch", "transport compute voucher scope does not match the request")
            try:
                await self._covenant_manager.redeem_compute_voucher(
                    response.compute_voucher,
                    expected_response_sha256=resp_sha256,
                    expected_scope_sha256=expected_scope,
                    per_call_cap_sompi=cap,
                )
            except CovenantError as exc:
                self._guard.release(reservation_id)
                raise RouteError(exc.code, exc.message) from exc
            cov_vault_id = response.compute_voucher.delegation.covenant_id

        try:
            result = RouteResult(
                provider_url=candidate.provider_url,
                payment_mode=mode,
                amount_sompi=amount,
                latency_ms=latency_ms,
                response_sha256=resp_sha256,
                data=_parse_data(response),
                covenant_vault_id=cov_vault_id,
                covenant_sequence=cov_seq,
                covenant_cumulative_settled_sompi=cov_cumulative,
            )
        finally:
            self._guard.commit(reservation_id, actual_sompi=amount, tx_id=response.tx_id)
        self._failures = 0
        return result
