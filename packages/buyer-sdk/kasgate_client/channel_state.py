"""Persisted buyer-side channel state (one JSON file per channel, atomic writes, single-process advisory lock).

The record is written BEFORE a voucher leaves the process, so a crash can never lose a signed voucher: on restart the
unacknowledged `pending` voucher is resent instead of a higher sequence being signed.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .channel_protocol import (
    ChannelParams,
    Hex32,
    Hex64,
    PositiveSettledSompi,
    PositiveSompi,
    Sompi,
)
from .exceptions import ChannelStateError

try:  # POSIX advisory locks; on other platforms the lock is a no-op
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

_ID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_STATE_DIR: Final = "~/.kasgate/channels"
STATE_DIR_ENV: Final = "KASGATE_CHANNEL_STATE_DIR"


class PendingVoucher(BaseModel):
    """A signed voucher whose outcome the gateway has not confirmed. `ambiguous` = an attempt ended without an answer
    (timeout, connection loss), so the gateway may already have committed it."""

    model_config = ConfigDict(extra="forbid")

    sequence: Annotated[int, Field(ge=1)]
    settled_sompi: PositiveSettledSompi
    sig: Hex64
    ambiguous: bool = False


class ChannelRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    status: Literal["funded", "open", "closed", "refunded"]
    slug: str
    covenant_id: Hex32
    buyer_pubkey: Hex32
    funding_txid: Hex32
    output_index: Sompi
    capacity_sompi: PositiveSompi
    price_sompi: PositiveSompi
    open_daa: Sompi
    params: ChannelParams
    last_sequence: Sompi = 0
    last_settled_sompi: Sompi = 0
    pending: PendingVoucher | None = None


class ChannelStateStore:
    """Directory of channel records. `lock()` takes a non-blocking exclusive flock so two processes cannot sign
    vouchers for the same state directory at once."""

    def __init__(self, directory: str | os.PathLike[str] | None = None) -> None:
        raw = (
            directory
            if directory is not None
            else os.environ.get(STATE_DIR_ENV, DEFAULT_STATE_DIR)
        )
        self.directory = Path(raw).expanduser()
        self._lock_fd: int | None = None

    def _path(self, covenant_id: str) -> Path:
        if not _ID_RE.match(covenant_id):
            raise ChannelStateError("channel id must be 64 lowercase hex characters")
        return self.directory / f"{covenant_id}.json"

    def lock(self) -> None:
        if self._lock_fd is not None or fcntl is None:
            return
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.directory / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise ChannelStateError(
                f"channel state directory {self.directory} is in use by another process"
            ) from exc
        self._lock_fd = fd

    def unlock(self) -> None:
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._lock_fd)
            self._lock_fd = None

    def load(self, covenant_id: str) -> ChannelRecord:
        path = self._path(covenant_id)
        try:
            return ChannelRecord.model_validate_json(path.read_text())
        except FileNotFoundError as exc:
            raise ChannelStateError(
                f"no persisted state for channel {covenant_id}"
            ) from exc
        except (ValidationError, ValueError, OSError) as exc:
            raise ChannelStateError(
                f"corrupt or unreadable state for channel {covenant_id}"
            ) from exc

    def save(self, record: ChannelRecord) -> None:
        path = self._path(record.covenant_id)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".json.tmp")
        data = json.dumps(record.model_dump(mode="json"), sort_keys=True).encode(
            "utf-8"
        )
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        dir_fd = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def exists(self, covenant_id: str) -> bool:
        return self._path(covenant_id).exists()

    def list_ids(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(
            p.stem for p in self.directory.glob("*.json") if _ID_RE.match(p.stem)
        )
