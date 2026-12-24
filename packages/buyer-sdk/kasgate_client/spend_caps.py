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
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .constants import SOMPI_PER_KAS
from .exceptions import ConfigurationError, LocalSpendCapError

HEADER_AGENT_BUDGET_KEY = "X-KasGate-Agent-Key"

_DECIMAL_RE = re.compile(r"^([0-9]+)(?:\.([0-9]{1,8}))?$")
_SOMPI_INT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,19})$")
_MAX_UINT64_SOMPI = (1 << 64) - 1
_AGENT_BUDGET_KEY_RE = re.compile(r"^kgb_[A-Za-z0-9_.-]{1,256}$")
_RETENTION_MS = 48 * 60 * 60 * 1000


@dataclass(frozen=True, slots=True)
class LocalSpendLedgerEntry:
    id: str
    timestamp_ms: int
    slug: str
    amount_sompi: str
    rail: str
    reference: str | None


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


def default_spend_ledger_path() -> Path:
    return Path.home() / ".kasgate" / "spend-ledger.json"


def _ensure_secure_dir(dir_path: Path) -> None:
    dir_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        try:
            os.chmod(dir_path, 0o700)
        except OSError:
            pass


def _atomic_write_secure_file(file_path: Path, content: str) -> None:
    dir_path = file_path.parent
    _ensure_secure_dir(dir_path)
    tmp_name = f".{file_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = dir_path / tmp_name
    fd: int | None = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(tmp_path, flags, 0o600)
        data = content.encode("utf-8")
        os.write(fd, data)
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


class UtcDailySpendLedger:
    """Persistent UTC daily spend ledger stored at ~/.kasgate/spend-ledger.json.

    Directory is created with mode 0700, file is written atomically with mode 0600,
    and corrupted/malformed JSON fails closed rather than silently resetting spent_today.
    """

    def __init__(
        self,
        file_path: str | Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        raw_path = default_spend_ledger_path() if file_path is None else Path(file_path).expanduser()
        self.file_path = raw_path.resolve()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _now_ms(self) -> int:
        dt = self._now_fn()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)

    def _read_entries(self) -> list[LocalSpendLedgerEntry]:
        if not self.file_path.exists():
            return []
        try:
            text = self.file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigurationError(f"Failed to read spend ledger at {self.file_path}: {exc}") from exc
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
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

    def spent_today_sompi(self) -> int:
        today = _utc_date_key(self._now_ms())
        total = 0
        for entry in self._read_entries():
            if _utc_date_key(entry.timestamp_ms) == today:
                total += int(entry.amount_sompi)
        return total

    def assert_within_daily_limit(self, amount_sompi: int, daily_limit_sompi: int) -> None:
        spent = self.spent_today_sompi()
        if spent + amount_sompi > daily_limit_sompi:
            raise LocalSpendCapError(
                cap_kind="daily_limit",
                amount_sompi=amount_sompi,
                cap_sompi=daily_limit_sompi,
                spent_today_sompi=spent,
            )

    def record_spend(
        self,
        *,
        amount_sompi: int,
        slug: str,
        rail: str,
        reference: str | None = None,
    ) -> LocalSpendLedgerEntry:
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
                for e in (*existing, entry)
            ],
        }
        _atomic_write_secure_file(self.file_path, json.dumps(payload, indent=2) + "\n")
        return entry


def is_paid_endpoint_url(url: str | httpx.URL) -> bool:
    """Return True when the URL targets a KasGate /p/{slug} endpoint."""
    try:
        return httpx.URL(str(url)).path.startswith("/p/")
    except (httpx.InvalidURL, ValueError):
        return False
