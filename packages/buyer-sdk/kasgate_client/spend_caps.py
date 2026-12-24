"""Client-side local spend caps (KASGATE_MAX_PER_CALL_KAS, KASGATE_DAILY_LIMIT_KAS),
persistent UTC daily spend ledger (~/.kasgate/spend-ledger.json), and scoped
agent budget key (KASGATE_AGENT_BUDGET_KEY) validation.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat as stat_module
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .constants import SOMPI_PER_KAS
from .exceptions import ConfigurationError, LocalSpendCapError

HEADER_AGENT_BUDGET_KEY = "X-KasGate-Agent-Key"

_DECIMAL_RE = re.compile(r"^([0-9]+)(?:\.([0-9]{1,8}))?$")
_SOMPI_INT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,19})$")
_MAX_UINT64_SOMPI = (1 << 64) - 1
_AGENT_BUDGET_KEY_RE = re.compile(r"^kgb_[A-Za-z0-9_.-]{1,256}$")
_RETENTION_MS = 48 * 60 * 60 * 1000
_DEFAULT_STALE_LOCK_SECONDS = 60.0
_DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class LocalSpendLedgerEntry:
    id: str
    timestamp_ms: int
    slug: str
    amount_sompi: str
    rail: str
    reference: str | None


@dataclass(frozen=True, slots=True)
class SpendReservation:
    id: str
    amount_sompi: int


def format_sompi_as_kas(sompi: int) -> str:
    """Format a non-negative integer sompi amount as a clean decimal KAS string."""
    if isinstance(sompi, bool) or not isinstance(sompi, int) or sompi < 0:
        raise ConfigurationError("sompi amount must be a non-negative integer")
    whole, frac = divmod(sompi, SOMPI_PER_KAS)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:08d}".rstrip("0")


def parse_kas_cap_to_sompi(value: object, label: str) -> int:
    """Parse a positive KAS cap value into exact integer sompi without float drift.

    Fails closed on bool, None, NaN, Infinity, <= 0, empty/whitespace strings,
    scientific notation strings, more than 8 decimal places (sub-sompi precision),
    or overflow past uint64.
    """
    if isinstance(value, bool) or value is None:
        raise ConfigurationError(f"Invalid {label}: must be a positive KAS decimal amount")

    raw: str
    if isinstance(value, int):
        if value <= 0:
            raise ConfigurationError(f"Invalid {label}: must be greater than zero")
        raw = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            raise ConfigurationError(f"Invalid {label}: must be a finite positive number")
        dec = Decimal(str(value))
        if not dec.is_finite() or dec <= 0:
            raise ConfigurationError(f"Invalid {label}: must be a finite positive number")
        raw = format(dec, "f")
    elif isinstance(value, Decimal):
        if not value.is_finite() or value <= 0:
            raise ConfigurationError(f"Invalid {label}: must be a finite positive Decimal")
        raw = format(value, "f")
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ConfigurationError(f"Invalid {label}: must be a positive KAS decimal amount")
    else:
        raise ConfigurationError(f"Invalid {label}: expected decimal string, int, float, or Decimal")

    match = _DECIMAL_RE.fullmatch(raw)
    if match is None:
        raise ConfigurationError(
            f"Invalid {label}: expected positive decimal KAS amount with up to 8 decimal places"
        )
    try:
        dec_val = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigurationError(f"Invalid {label}: malformed decimal amount") from exc

    sompi_dec = dec_val * Decimal(SOMPI_PER_KAS)
    if sompi_dec != int(sompi_dec):
        raise ConfigurationError(f"Invalid {label}: exceeds 8 decimal places (sub-sompi precision)")
    sompi = int(sompi_dec)
    if sompi <= 0:
        raise ConfigurationError(f"Invalid {label}: must be greater than zero")
    if sompi > _MAX_UINT64_SOMPI:
        raise ConfigurationError(f"Invalid {label}: exceeds uint64 sompi maximum")
    return sompi


def validate_agent_budget_key(value: object) -> str:
    """Validate a scoped KasGate agent budget key (kgb_...).

    Fails closed on non-string, missing prefix, whitespace, or control/CRLF characters
    without echoing the secret value.
    """
    if not isinstance(value, str) or _AGENT_BUDGET_KEY_RE.fullmatch(value) is None:
        raise ConfigurationError(
            "Invalid agent_budget_key / KASGATE_AGENT_BUDGET_KEY: must start with kgb_ "
            "and contain only ASCII token characters with no whitespace or control characters"
        )
    return value


def _default_port(scheme: str) -> int | None:
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def normalize_gateway_origin(value: object, label: str = "gateway_url") -> str | None:
    """Normalize a configured KasGate gateway URL to scheme://host[:port] (lowercase host).

    Returns None when unset; fails closed on a non-string, malformed, or non-http(s) value.
    """
    if value is None:
        return None
    if isinstance(value, httpx.URL):
        value = str(value)
    if not isinstance(value, str):
        raise ConfigurationError(f"Invalid {label}: expected an http(s) URL string")
    trimmed = value.strip()
    if not trimmed:
        return None
    try:
        parts = urlsplit(trimmed)
        port = parts.port
    except ValueError as exc:
        raise ConfigurationError(f"Invalid {label}: expected an absolute http(s) URL") from exc
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise ConfigurationError(f"Invalid {label}: expected an absolute http(s) URL")
    if port is not None and port != _default_port(scheme):
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def should_attach_agent_budget_key(url: str | httpx.URL, gateway_origin: str | None) -> bool:
    """X-KasGate-Agent-Key is attached ONLY to /p/{slug} requests on the configured gateway origin.

    With no configured gateway origin the header is never attached (fail closed).
    """
    if gateway_origin is None:
        return False
    try:
        parts = urlsplit(str(url))
        origin = normalize_gateway_origin(f"{parts.scheme}://{parts.netloc}")
    except (ValueError, ConfigurationError):
        return False
    return origin == gateway_origin and parts.path.startswith("/p/")


def is_paid_endpoint_url(url: str | httpx.URL) -> bool:
    """Return True when the URL path targets a /p/{slug} endpoint (origin not checked)."""
    try:
        return httpx.URL(str(url)).path.startswith("/p/")
    except (httpx.InvalidURL, ValueError):
        return False


def default_spend_ledger_path() -> Path:
    return Path.home() / ".kasgate" / "spend-ledger.json"


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _ensure_secure_dir(dir_path: Path) -> None:
    st = _lstat(dir_path)
    if st is None:
        dir_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = _lstat(dir_path)
    if st is None:
        raise ConfigurationError(f"Spend ledger directory {dir_path} could not be created")
    if stat_module.S_ISLNK(st.st_mode):
        raise ConfigurationError(f"Refusing to use symlinked spend ledger directory {dir_path}")
    if not stat_module.S_ISDIR(st.st_mode):
        raise ConfigurationError(f"Spend ledger directory {dir_path} is not a directory")
    if os.name != "nt" and (st.st_mode & 0o022) != 0:
        raise ConfigurationError(
            f"Refusing to use group or world writable spend ledger directory {dir_path} "
            f"(mode {stat_module.S_IMODE(st.st_mode):04o})"
        )


def _assert_secure_ledger_file(file_path: Path) -> os.stat_result | None:
    st = _lstat(file_path)
    if st is None:
        return None
    if stat_module.S_ISLNK(st.st_mode):
        raise ConfigurationError(f"Refusing to use symlinked spend ledger {file_path}")
    if not stat_module.S_ISREG(st.st_mode):
        raise ConfigurationError(f"Spend ledger {file_path} is not a regular file")
    if os.name != "nt" and (st.st_mode & 0o077) != 0:
        raise ConfigurationError(
            f"Refusing to use spend ledger {file_path} with mode "
            f"{stat_module.S_IMODE(st.st_mode):04o}: run chmod 600 on it"
        )
    return st


def _atomic_write_secure_file(file_path: Path, content: str) -> None:
    dir_path = file_path.parent
    _ensure_secure_dir(dir_path)
    _assert_secure_ledger_file(file_path)
    tmp_path = dir_path / f".{file_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, content.encode("utf-8"))
        os.fsync(fd)
        os.close(fd)
        fd = None
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, file_path)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _utc_date_key(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class UtcDailySpendLedger:
    """Persistent UTC daily spend ledger stored at ~/.kasgate/spend-ledger.json.

    Directory is created with mode 0700, file is written atomically with mode 0600, and a
    corrupted ledger, a symlinked directory or file, or a group/other readable ledger fails closed.

    Spend is RESERVED before signing inside a cross-process lockfile (ledger plus .lock suffix,
    O_CREAT | O_EXCL) so concurrent processes cannot exceed the daily limit or lose writes. A
    reservation is released only when signing or building fails locally before anything was sent;
    once a signed payment may have left the process the reservation is kept.
    """

    def __init__(
        self,
        file_path: str | Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
        *,
        lock_timeout_seconds: float = _DEFAULT_LOCK_TIMEOUT_SECONDS,
        stale_lock_seconds: float = _DEFAULT_STALE_LOCK_SECONDS,
    ) -> None:
        raw_path = default_spend_ledger_path() if file_path is None else Path(file_path).expanduser()
        self.file_path = Path(os.path.abspath(raw_path))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock_timeout_seconds = lock_timeout_seconds
        self._stale_lock_seconds = stale_lock_seconds

    def _now_ms(self) -> int:
        dt = self._now_fn()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the cross-process lockfile for this ledger."""
        lock_path = self.file_path.with_name(self.file_path.name + ".lock")
        _ensure_secure_dir(lock_path.parent)
        deadline = time.monotonic() + self._lock_timeout_seconds
        attempt = 0
        acquired = False
        try:
            while True:
                try:
                    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    st = _lstat(lock_path)
                    if st is None:
                        continue
                    if stat_module.S_ISLNK(st.st_mode):
                        raise ConfigurationError(
                            f"Refusing to use symlinked spend ledger lock {lock_path}"
                        ) from None
                    lock_pid: int | None = None
                    try:
                        parsed = json.loads(lock_path.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            pid = parsed.get("pid")
                            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                                lock_pid = pid
                    except (OSError, ValueError):
                        lock_pid = None
                    if lock_pid is not None:
                        evict = lock_pid != os.getpid() and not _pid_alive(lock_pid)
                    else:
                        evict = time.time() - st.st_mtime > self._stale_lock_seconds
                    if evict:
                        try:
                            lock_path.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                    if time.monotonic() >= deadline:
                        raise ConfigurationError(
                            f"Timed out waiting for spend ledger lock {lock_path}"
                        ) from None
                    attempt += 1
                    time.sleep(min(0.05, 0.01 * attempt))
                    continue
                try:
                    os.write(
                        fd,
                        json.dumps({"pid": os.getpid(), "createdAtMs": int(time.time() * 1000)}).encode(
                            "utf-8"
                        ),
                    )
                finally:
                    os.close(fd)
                acquired = True
                break
            yield
        finally:
            if acquired:
                try:
                    lock_path.unlink()
                except FileNotFoundError:
                    pass

    def _read_entries(self) -> list[LocalSpendLedgerEntry]:
        if _lstat(self.file_path.parent) is not None:
            _ensure_secure_dir(self.file_path.parent)
        if _assert_secure_ledger_file(self.file_path) is None:
            return []
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.file_path, flags)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ConfigurationError(f"Failed to read spend ledger at {self.file_path}: {exc}") from exc
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigurationError(f"Failed to read spend ledger at {self.file_path}: {exc}") from exc
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ConfigurationError(f"Spend ledger at {self.file_path} is corrupted (invalid JSON)") from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError(f"Spend ledger at {self.file_path} has invalid root structure")
        if parsed.get("version") != 1 or not isinstance(parsed.get("entries"), list):
            raise ConfigurationError(f"Spend ledger at {self.file_path} has invalid version or entries field")
        valid: list[LocalSpendLedgerEntry] = []
        for item in parsed["entries"]:
            if not isinstance(item, dict):
                raise ConfigurationError("Spend ledger contains malformed entry")
            entry_id = item.get("id")
            ts_ms = item.get("timestampMs")
            slug = item.get("slug")
            amount_sompi = item.get("amountSompi")
            rail = item.get("rail")
            ref = item.get("reference")
            if (
                not isinstance(entry_id, str)
                or isinstance(ts_ms, bool)
                or not isinstance(ts_ms, (int, float))
                or not math.isfinite(ts_ms)
                or not isinstance(slug, str)
                or not isinstance(amount_sompi, str)
                or _SOMPI_INT_RE.fullmatch(amount_sompi) is None
                or not isinstance(rail, str)
            ):
                raise ConfigurationError(
                    "Spend ledger entry is missing required fields or has invalid amountSompi"
                )
            valid.append(
                LocalSpendLedgerEntry(
                    id=entry_id,
                    timestamp_ms=int(ts_ms),
                    slug=slug,
                    amount_sompi=amount_sompi,
                    rail=rail,
                    reference=ref if isinstance(ref, str) else None,
                )
            )
        return valid

    def _write_entries(self, entries: list[LocalSpendLedgerEntry]) -> None:
        payload = {
            "version": 1,
            "entries": [
                {
                    "id": e.id,
                    "timestampMs": e.timestamp_ms,
                    "slug": e.slug,
                    "amountSompi": e.amount_sompi,
                    "rail": e.rail,
                    "reference": e.reference,
                }
                for e in entries
            ],
        }
        _atomic_write_secure_file(self.file_path, json.dumps(payload, indent=2) + "\n")

    def _spent_today_from(self, entries: list[LocalSpendLedgerEntry]) -> int:
        today = _utc_date_key(self._now_ms())
        return sum(int(e.amount_sompi) for e in entries if _utc_date_key(e.timestamp_ms) == today)

    def spent_today_sompi(self) -> int:
        with self.locked():
            return self._spent_today_from(self._read_entries())

    def assert_within_daily_limit(self, amount_sompi: int, daily_limit_sompi: int) -> None:
        spent = self.spent_today_sompi()
        if spent + amount_sompi > daily_limit_sompi:
            raise LocalSpendCapError(
                cap_kind="daily_limit",
                amount_sompi=amount_sompi,
                cap_sompi=daily_limit_sompi,
                spent_today_sompi=spent,
            )

    def reserve_spend(
        self,
        *,
        amount_sompi: int,
        daily_limit_sompi: int,
        slug: str,
        rail: str,
    ) -> SpendReservation:
        """Atomically check the daily limit and persist a reservation BEFORE signing or broadcasting."""
        with self.locked():
            entries = self._read_entries()
            spent = self._spent_today_from(entries)
            if spent + amount_sompi > daily_limit_sompi:
                raise LocalSpendCapError(
                    cap_kind="daily_limit",
                    amount_sompi=amount_sompi,
                    cap_sompi=daily_limit_sompi,
                    spent_today_sompi=spent,
                )
            now_ms = self._now_ms()
            cutoff = now_ms - _RETENTION_MS
            entry = LocalSpendLedgerEntry(
                id=str(uuid.uuid4()),
                timestamp_ms=now_ms,
                slug=slug,
                amount_sompi=str(amount_sompi),
                rail=rail,
                reference=None,
            )
            self._write_entries([e for e in entries if e.timestamp_ms > cutoff] + [entry])
            return SpendReservation(id=entry.id, amount_sompi=amount_sompi)

    def release_reservation(self, reservation: SpendReservation | None) -> None:
        """Release a reservation ONLY when signing or building failed locally before anything was sent."""
        if reservation is None:
            return
        with self.locked():
            entries = self._read_entries()
            kept = [e for e in entries if e.id != reservation.id]
            if len(kept) != len(entries):
                self._write_entries(kept)

    def finalize_reservation(
        self, reservation: SpendReservation | None, reference: str | None
    ) -> None:
        """Keep a reservation as spent and attach the txid reference when known."""
        if reservation is None or reference is None:
            return
        with self.locked():
            entries = self._read_entries()
            changed = False
            updated: list[LocalSpendLedgerEntry] = []
            for e in entries:
                if e.id == reservation.id:
                    changed = True
                    updated.append(
                        LocalSpendLedgerEntry(
                            id=e.id,
                            timestamp_ms=e.timestamp_ms,
                            slug=e.slug,
                            amount_sompi=e.amount_sompi,
                            rail=e.rail,
                            reference=reference,
                        )
                    )
                else:
                    updated.append(e)
            if changed:
                self._write_entries(updated)

    def record_spend(
        self,
        *,
        amount_sompi: int,
        slug: str,
        rail: str,
        reference: str | None = None,
    ) -> LocalSpendLedgerEntry:
        with self.locked():
            now_ms = self._now_ms()
            cutoff = now_ms - _RETENTION_MS
            existing = [e for e in self._read_entries() if e.timestamp_ms > cutoff]
            entry = LocalSpendLedgerEntry(
                id=str(uuid.uuid4()),
                timestamp_ms=now_ms,
                slug=slug,
                amount_sompi=str(amount_sompi),
                rail=rail,
                reference=reference,
            )
            self._write_entries([*existing, entry])
            return entry
