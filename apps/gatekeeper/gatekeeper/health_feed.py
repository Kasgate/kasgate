"""GateKeeper public health feed: strict models and a rolling 24h store (testnet-10 only).

The canary loop appends one run (a list of :class:`CanaryCheckResult`) per cycle. Runs older than 24 hours are
pruned on every write and on load. The store persists to `GATEKEEPER_DATA_DIR/health_feed.json` with an atomic
write (temporary file in the same directory, fsync, then `os.replace`), so a crash mid-write never leaves a torn
file. A missing, unreadable or corrupt file starts an empty feed instead of failing startup.

Status (from the most recent run inside the window)
    offline   no run recorded in the last 24 hours (fresh start, or every run aged out), or the latest run is
              stale: older than max(3 * canary_interval_seconds, 900 s), so a dead canary never stays "healthy"
    healthy   every check of the latest run passed
    degraded  some, but not all, checks of the latest run failed
    down      every check of the latest run failed

`uptime_24h_pct` is the share of passed checks across all runs in the window (0.0 to 100.0, two
decimals), and 0.0 while the window is empty.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

__all__ = [
    "FEED_FILENAME",
    "FEED_NETWORK",
    "FEED_VERSION",
    "HEALTH_WINDOW",
    "STALE_MIN_SECONDS",
    "CanaryCheckResult",
    "CanaryRun",
    "HealthFeedStore",
    "HealthStatus",
    "PublicHealthFeed",
    "compute_status",
    "compute_uptime_pct",
    "isoformat_utc",
    "parse_iso_utc",
]

logger = logging.getLogger("gatekeeper.health_feed")

FEED_FILENAME: Final = "health_feed.json"
FEED_NETWORK: Final = "kaspa:testnet-10"
FEED_VERSION: Final = 1
HEALTH_WINDOW: Final = timedelta(hours=24)
MAX_STORED_RUNS: Final = 10_000
MAX_ERROR_CHARS: Final = 300
STALE_INTERVALS: Final = 3
STALE_MIN_SECONDS: Final = 900

HealthStatus = Literal["healthy", "degraded", "down", "offline"]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
LatencyMs = Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


def isoformat_utc(ts: datetime) -> str:
    """Render a timestamp as ISO-8601 UTC with a trailing `Z` (millisecond precision)."""
    if ts.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp that carries a zone (`Z` or an offset) into an aware UTC datetime."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must carry a UTC offset")
    return parsed.astimezone(UTC)


def _validate_iso_utc(value: str) -> str:
    try:
        return isoformat_utc(parse_iso_utc(value))
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 UTC timestamp: {value!r}") from exc


class CanaryCheckResult(BaseModel):
    """One probe result inside a canary run. `target` is a public label, never a URL or a secret."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    target: Annotated[StrictStr, Field(min_length=1, max_length=120)]
    kind: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    ok: StrictBool
    latency_ms: LatencyMs
    status_code: Annotated[StrictInt, Field(ge=100, le=599)] | None
    payment_mode: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    amount_sompi: NonNegativeInt
    checked_at: StrictStr
    error: Annotated[StrictStr, Field(max_length=MAX_ERROR_CHARS)] | None = None

    @field_validator("checked_at")
    @classmethod
    def _checked_at(cls, value: str) -> str:
        return _validate_iso_utc(value)


class CanaryRun(BaseModel):
    """One canary cycle as persisted in `health_feed.json`."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    run_at: StrictStr
    checks: list[CanaryCheckResult]

    @field_validator("run_at")
    @classmethod
    def _run_at(cls, value: str) -> str:
        return _validate_iso_utc(value)


class PublicHealthFeed(BaseModel):
    """The public `GET /v1/gatekeeper/health` payload (no secrets, no internal URLs)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status: HealthStatus
    network: Literal["kaspa:testnet-10", "kaspa:mainnet"] = FEED_NETWORK
    updated_at: StrictStr
    canary_interval_seconds: Annotated[StrictInt, Field(ge=0)]
    uptime_24h_pct: Annotated[float, Field(ge=0.0, le=100.0, allow_inf_nan=False)]
    spend_today_sompi: NonNegativeInt
    daily_cap_sompi: NonNegativeInt
    last_24h_runs: NonNegativeInt
    checks: list[CanaryCheckResult]

    @field_validator("updated_at")
    @classmethod
    def _updated_at(cls, value: str) -> str:
        return _validate_iso_utc(value)


class _FeedFile(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Literal[1]
    runs: list[CanaryRun]


def staleness_threshold_seconds(canary_interval_seconds: int) -> float:
    """A latest run older than this is stale: max(3 * canary interval, 15 minutes)."""
    return float(max(STALE_INTERVALS * canary_interval_seconds, STALE_MIN_SECONDS))


def compute_status(runs: Sequence[CanaryRun]) -> HealthStatus:
    """Status from the latest run: healthy (all ok), degraded (some failed), down (all failed or empty)."""
    if not runs:
        return "offline"
    latest = runs[-1].checks
    if not latest:
        return "down"
    passed = sum(1 for check in latest if check.ok)
    if passed == len(latest):
        return "healthy"
    if passed == 0:
        return "down"
    return "degraded"


def compute_uptime_pct(runs: Sequence[CanaryRun]) -> float:
    """Share of passed checks across `runs`, as a percentage rounded to two decimals (0.0 when empty)."""
    total = sum(len(run.checks) for run in runs)
    if total == 0:
        return 0.0
    passed = sum(1 for run in runs for check in run.checks if check.ok)
    return round(passed * 100.0 / total, 2)


class HealthFeedStore:
    """Thread-safe rolling 24h canary history persisted atomically to `<data_dir>/health_feed.json`."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        network: str = FEED_NETWORK,
        window: timedelta = HEALTH_WINDOW,
    ) -> None:
        if window <= timedelta(0):
            raise ValueError("window must be positive")
        if network not in ("kaspa:testnet-10", "kaspa:mainnet"):
            raise ValueError("network must be 'kaspa:testnet-10' or 'kaspa:mainnet'")
        self._network = network
        self._data_dir = Path(data_dir)
        self._path = self._data_dir / FEED_FILENAME
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._window = window
        self._lock = threading.Lock()
        self._runs: list[CanaryRun] = self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)

    def _load(self) -> list[CanaryRun]:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning("health feed unreadable, starting empty: %s", type(exc).__name__)
            return []
        try:
            parsed = _FeedFile.model_validate(json.loads(raw))
        except (ValueError, ValidationError) as exc:
            logger.warning("health feed corrupt, starting empty: %s", type(exc).__name__)
            return []
        return self._prune(parsed.runs, self._now())

    def _prune(self, runs: Sequence[CanaryRun], now: datetime) -> list[CanaryRun]:
        cutoff = now - self._window
        kept = [run for run in runs if parse_iso_utc(run.run_at) > cutoff]
        kept.sort(key=lambda run: parse_iso_utc(run.run_at))
        return kept[-MAX_STORED_RUNS:]

    def _write(self, runs: Sequence[CanaryRun]) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = _FeedFile(version=FEED_VERSION, runs=list(runs)).model_dump_json()
        fd, tmp_name = tempfile.mkstemp(prefix=".health_feed.", suffix=".tmp", dir=self._data_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def record_run(self, checks: Sequence[CanaryCheckResult], *, run_at: datetime | None = None) -> CanaryRun:
        """Append one run, prune the window and persist atomically. Returns the stored run."""
        now = self._now()
        run = CanaryRun(run_at=isoformat_utc(run_at or now), checks=list(checks))
        with self._lock:
            runs = self._prune([*self._runs, run], now)
            self._write(runs)
            self._runs = runs
        return run

    def runs(self) -> list[CanaryRun]:
        """Runs currently inside the 24h window, oldest first."""
        with self._lock:
            return self._prune(self._runs, self._now())

    def build_feed(
        self,
        *,
        canary_interval_seconds: int,
        spend_today_sompi: int,
        daily_cap_sompi: int,
    ) -> PublicHealthFeed:
        """Assemble the public feed from the in-window runs (latest run's checks are published)."""
        now = self._now()
        runs = self.runs()
        latest_checks = list(runs[-1].checks) if runs else []
        status = compute_status(runs)
        if runs:
            age = (now - parse_iso_utc(runs[-1].run_at)).total_seconds()
            if age > staleness_threshold_seconds(canary_interval_seconds):
                status = "offline"
        return PublicHealthFeed(
            status=status,
            network=self._network,  # type: ignore[arg-type]
            updated_at=isoformat_utc(now),
            canary_interval_seconds=canary_interval_seconds,
            uptime_24h_pct=compute_uptime_pct(runs),
            spend_today_sompi=max(0, spend_today_sompi),
            daily_cap_sompi=max(0, daily_cap_sompi),
            last_24h_runs=len(runs),
            checks=latest_checks,
        )
