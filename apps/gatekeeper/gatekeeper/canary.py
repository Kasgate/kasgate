"""GateKeeper 24/7 canary loop: free TN10 probes every cycle plus a SpendGuard-capped paid probe.

Every cycle (CANARY_INTERVAL_SECONDS, default 300) the runner:
    1. probes each configured free target (plain HTTP GET, 2xx is a pass; a Cloudflare challenge is a failure),
    2. probes the wired L1 client (get_network_status, must report is_synced),
    3. every paid_every_cycles cycles, runs one paid probe if a paid target, a SpendGuard and a PaidProbe are wired,
    4. appends the run to the HealthFeedStore (atomic write).

One failing probe never stops the loop: every probe catches its own errors, and the loop catches anything a cycle
raises. Cancellation (FastAPI lifespan shutdown) propagates and ends the loop cleanly.

Paid probe and the spend cap (testnet-10 only, never more than the SpendGuard allows)
    - Skipped, with no check recorded, when the daily budget left is below the probe amount, or reserve() raises
      (SpendCapExceededError or any other denial). Hitting the cap is expected and never crashes or degrades the feed.
    - PaidProbeNotSentError from the probe releases the reservation (nothing was signed or sent).
    - A response, any other exception, a timeout or a cancellation commits the reservation: the payment may have
      been broadcast, and undercounting the cap is the unsafe direction (same rule as the router).

SpendGuardProtocol matches gatekeeper.spend_guard.SpendGuard (PR 1) and the router's SpendGuardProtocol (PR 4):
synchronous reserve / commit / release keyed by reservation_id, plus get_spend_summary for the public feed.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, cast, runtime_checkable
from urllib.parse import urlsplit

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
)

from gatekeeper.health_feed import (
    MAX_ERROR_CHARS,
    CanaryCheckResult,
    CanaryRun,
    HealthFeedStore,
    isoformat_utc,
)

__all__ = [
    "DEFAULT_CANARY_INTERVAL_SECONDS",
    "L1_TARGET_NAME",
    "CanaryConfig",
    "CanaryRunner",
    "CanaryTarget",
    "L1HealthProbeProtocol",
    "PaidCanaryTarget",
    "PaidProbe",
    "PaidProbeNotSentError",
    "PaidProbeOutcome",
    "SpendGuardProtocol",
    "SpendReservationProtocol",
    "SpendSummaryProtocol",
    "load_spend_guard",
    "validate_target_url",
]

logger = logging.getLogger("gatekeeper.canary")

DEFAULT_CANARY_INTERVAL_SECONDS: Final = 300
DEFAULT_PAID_EVERY_CYCLES: Final = 12
L1_TARGET_NAME: Final = "kaspa-tn10-l1"
MAINNET_L1_TARGET_NAME: Final = "kaspa-mainnet-l1"
CANARY_MEMO_PREFIX: Final = "gatekeeper_canary"
_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")

PaymentMode = Literal["channel_voucher", "prepaid", "on_chain"]


def validate_target_url(value: str) -> str:
    """An http(s) URL with a host and no credentials or fragment."""
    cleaned = value.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("target url must be an http:// or https:// URL with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("target url must not carry credentials")
    if parts.fragment:
        raise ValueError("target url must not carry a fragment")
    return cleaned


def _validate_name(value: str) -> str:
    if not _NAME_RE.fullmatch(value):
        raise ValueError("target name must be 1-120 chars of letters, digits, '.', '_', ':' or '-'")
    return value


class CanaryTarget(BaseModel):
    """A free probe: GET url, pass on 2xx. name is the public label shown in the feed (never the URL)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: StrictStr
    url: StrictStr
    kind: Annotated[StrictStr, Field(min_length=1, max_length=40)] = "free_http"

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_name(value)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_target_url(value)


class PaidCanaryTarget(BaseModel):
    """The paid probe: one KasGate 402 call (testnet-10) of at most amount_sompi."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: StrictStr
    url: StrictStr
    amount_sompi: Annotated[StrictInt, Field(gt=0)]
    payment_mode: PaymentMode = "on_chain"

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _validate_name(value)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_target_url(value)


class CanaryConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    interval_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = float(DEFAULT_CANARY_INTERVAL_SECONDS)
    probe_timeout_seconds: Annotated[float, Field(gt=0, le=60, allow_inf_nan=False)] = 10.0
    paid_every_cycles: Annotated[StrictInt, Field(ge=1)] = DEFAULT_PAID_EVERY_CYCLES
    targets: tuple[CanaryTarget, ...] = ()
    paid_target: PaidCanaryTarget | None = None


@runtime_checkable
class SpendReservationProtocol(Protocol):
    @property
    def reservation_id(self) -> str: ...


@runtime_checkable
class SpendSummaryProtocol(Protocol):
    @property
    def today_spent_sompi(self) -> int: ...

    @property
    def remaining_daily_sompi(self) -> int: ...

    @property
    def max_daily_sompi(self) -> int: ...


@runtime_checkable
class SpendGuardProtocol(Protocol):
    """Matches gatekeeper.spend_guard.SpendGuard (PR 1); a superset of the router's SpendGuardProtocol (PR 4)."""

    def reserve(self, amount_sompi: int, *, memo: str = "") -> SpendReservationProtocol: ...

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object: ...

    def release(self, reservation_id: str) -> None: ...

    def get_spend_summary(self) -> SpendSummaryProtocol: ...


@runtime_checkable
class L1HealthProbeProtocol(Protocol):
    """The slice of gatekeeper.l1_data.L1DataClient (PR 1) the canary uses."""

    async def get_network_status(self) -> object: ...


class PaidProbeNotSentError(Exception):
    """Raised by a PaidProbe when nothing was signed or broadcast (the reservation is released)."""


class PaidProbeOutcome(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status_code: Annotated[StrictInt, Field(ge=100, le=599)]
    tx_id: StrictStr | None = None
    actual_sompi: Annotated[StrictInt, Field(ge=0)] | None = None

    @field_validator("tx_id")
    @classmethod
    def _tx_id(cls, value: str | None) -> str | None:
        if value is not None and not _TX_ID_RE.fullmatch(value):
            raise ValueError("tx_id must be 64 lowercase hex characters")
        return value


class PaidProbe(Protocol):
    """Pays for and performs one paid 402 call. Raise PaidProbeNotSentError only when nothing was sent."""

    async def __call__(self, target: PaidCanaryTarget) -> PaidProbeOutcome: ...


def _error_text(exc: BaseException) -> str:
    """Exception class name only: messages can carry URLs or upstream text that must not reach the public feed."""
    return type(exc).__name__[:MAX_ERROR_CHARS]


def load_spend_guard(data_dir: Path, *, max_per_call_sompi: int, max_daily_sompi: int) -> SpendGuardProtocol | None:
    """Build PR 1's SQLite SpendGuard when gatekeeper.spend_guard is importable, else None (paid canary off)."""
    try:
        module = importlib.import_module("gatekeeper.spend_guard")
    except ImportError:
        logger.info("gatekeeper.spend_guard not available; paid canary disabled")
        return None
    factory = cast(Callable[..., object], module.SpendGuard)
    guard = factory(data_dir, max_per_call_sompi=max_per_call_sompi, max_daily_sompi=max_daily_sompi)
    if not isinstance(guard, SpendGuardProtocol):
        raise TypeError("gatekeeper.spend_guard.SpendGuard does not implement SpendGuardProtocol")
    return guard


class CanaryRunner:
    """Runs canary cycles and records each one in the HealthFeedStore."""

    def __init__(
        self,
        store: HealthFeedStore,
        config: CanaryConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        l1_client: L1HealthProbeProtocol | None = None,
        spend_guard: SpendGuardProtocol | None = None,
        paid_probe: PaidProbe | None = None,
        clock: Callable[[], datetime] | None = None,
        timer: Callable[[], float] = time.perf_counter,
        network: str = "kaspa:testnet-10",
    ) -> None:
        self._l1_target_name = MAINNET_L1_TARGET_NAME if network == "kaspa:mainnet" else L1_TARGET_NAME
        self._store = store
        self._config = config
        self._http = http_client
        self._owns_http = http_client is None
        self._l1 = l1_client
        self._guard = spend_guard
        self._paid_probe = paid_probe
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._timer = timer
        self._cycle = 0
        self._task: asyncio.Task[None] | None = None

    @property
    def config(self) -> CanaryConfig:
        return self._config

    @property
    def cycles(self) -> int:
        return self._cycle

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _now_iso(self) -> str:
        return isoformat_utc(self._clock())

    def _elapsed_ms(self, started: float) -> float:
        return round(max(0.0, (self._timer() - started) * 1000.0), 3)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self._config.probe_timeout_seconds),
                follow_redirects=False,
                headers={"User-Agent": "kasgate-gatekeeper-canary/0.1", "Accept": "application/json"},
            )
        return self._http

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _probe_http(self, target: CanaryTarget) -> CanaryCheckResult:
        started = self._timer()
        status_code: int | None = None
        error: str | None = None
        ok = False
        try:
            probed_status, challenged = await asyncio.wait_for(
                self._head_only_get(target.url), timeout=self._config.probe_timeout_seconds
            )
            if challenged:
                error = "cloudflare_challenge"
            elif 200 <= probed_status < 300:
                ok = True
            else:
                error = f"http_{probed_status}"
            status_code = probed_status
        except Exception as exc:
            error = _error_text(exc)
        return CanaryCheckResult(
            target=target.name,
            kind=target.kind,
            ok=ok,
            latency_ms=self._elapsed_ms(started),
            status_code=status_code,
            payment_mode="free",
            amount_sompi=0,
            checked_at=self._now_iso(),
            error=error,
        )

    async def _head_only_get(self, url: str) -> tuple[int, bool]:
        """Stream the response, read only status and the cf-mitigated header, and close without reading the body."""
        async with self._client().stream("GET", url) as response:
            challenged = response.headers.get("cf-mitigated", "").lower() == "challenge"
            return response.status_code, challenged

    async def _probe_l1(self, client: L1HealthProbeProtocol) -> CanaryCheckResult:
        started = self._timer()
        error: str | None = None
        ok = False
        try:
            status = await asyncio.wait_for(client.get_network_status(), timeout=self._config.probe_timeout_seconds)
            if getattr(status, "is_synced", True) is True:
                ok = True
            else:
                error = "not_synced"
        except Exception as exc:
            error = _error_text(exc)
        return CanaryCheckResult(
            target=self._l1_target_name,
            kind="l1_network",
            ok=ok,
            latency_ms=self._elapsed_ms(started),
            status_code=None,
            payment_mode="free",
            amount_sompi=0,
            checked_at=self._now_iso(),
            error=error,
        )

    def _paid_due(self) -> bool:
        return (self._cycle - 1) % self._config.paid_every_cycles == 0

    async def _probe_paid(
        self, target: PaidCanaryTarget, guard: SpendGuardProtocol, probe: PaidProbe
    ) -> CanaryCheckResult | None:
        amount = target.amount_sompi
        try:
            summary = guard.get_spend_summary()
            if summary.remaining_daily_sompi < amount:
                logger.info("paid canary skipped: daily spend cap reached")
                return None
            reservation = guard.reserve(amount, memo=f"{CANARY_MEMO_PREFIX} {target.payment_mode} {target.name}")
            reservation_id = reservation.reservation_id
        except Exception as exc:
            logger.info("paid canary skipped: spend guard denied (%s)", type(exc).__name__)
            return None

        started = self._timer()
        status_code: int | None = None
        error: str | None = None
        ok = False
        settled = amount
        try:
            outcome = await asyncio.wait_for(probe(target), timeout=self._config.probe_timeout_seconds)
        except PaidProbeNotSentError as exc:
            guard.release(reservation_id)
            settled = 0
            error = _error_text(exc)
        except asyncio.CancelledError:
            self._commit(guard, reservation_id, amount, None)
            raise
        except Exception as exc:
            self._commit(guard, reservation_id, amount, None)
            error = _error_text(exc)
        else:
            settled = amount if outcome.actual_sompi is None else min(outcome.actual_sompi, amount)
            self._commit(guard, reservation_id, settled, outcome.tx_id)
            status_code = outcome.status_code
            if 200 <= outcome.status_code < 300:
                ok = True
            else:
                error = f"http_{outcome.status_code}"
        return CanaryCheckResult(
            target=target.name,
            kind="paid_402",
            ok=ok,
            latency_ms=self._elapsed_ms(started),
            status_code=status_code,
            payment_mode=target.payment_mode,
            amount_sompi=settled,
            checked_at=self._now_iso(),
            error=error,
        )

    @staticmethod
    def _commit(guard: SpendGuardProtocol, reservation_id: str, amount: int, tx_id: str | None) -> None:
        try:
            guard.commit(reservation_id, actual_sompi=amount, tx_id=tx_id)
        except Exception as exc:
            logger.error("paid canary commit failed (%s); reservation stays held", type(exc).__name__)

    async def run_once(self) -> CanaryRun:
        """Run one cycle and persist it. Probe failures become failed checks, never exceptions."""
        self._cycle += 1
        checks: list[CanaryCheckResult] = list(
            await asyncio.gather(*(self._probe_http(target) for target in self._config.targets))
        )
        if self._l1 is not None:
            checks.append(await self._probe_l1(self._l1))
        paid = self._config.paid_target
        if paid is not None and self._guard is not None and self._paid_probe is not None and self._paid_due():
            result = await self._probe_paid(paid, self._guard, self._paid_probe)
            if result is not None:
                checks.append(result)
        return await asyncio.to_thread(self._store.record_run, checks)

    async def run_forever(self) -> None:
        """Run cycles until cancelled. A cycle that raises is logged and the loop keeps going."""
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("canary cycle failed (%s); continuing", type(exc).__name__)
            await asyncio.sleep(self._config.interval_seconds)

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever(), name="gatekeeper-canary")
        return self._task

    async def stop(self) -> None:
        """Cancel the loop and wait for it to finish, then close the owned HTTP client."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.aclose()
