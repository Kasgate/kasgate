"""GateKeeper v2 Phase 2 (GK-2.2): non-blocking Telegram, Slack and HMAC-signed HTTP webhook alerts with SSRF guards."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

AlertKind = Literal["webhook", "telegram", "slack"]
Resolver = Callable[[str], Sequence[str]]
Transport = Callable[[str, bytes, dict[str, str]], Awaitable[int]]

MILESTONES: tuple[int, ...] = (50, 80, 100)

_BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
        "64:ff9b::/96",
    )
)
_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal"}


class WebhookUrlRejected(ValueError):
    """Raised when an alert target URL fails SSRF validation."""


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


def _ip_blocked(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local:
        return True
    return any(ip.version == net.version and ip in net for net in _BLOCKED_NETS)


def _literal_ip(host: str) -> str | None:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    # Reject alternative numeric encodings (decimal, octal, hex) that some resolvers accept.
    if host.replace(".", "").isdigit() or host.lower().startswith("0x"):
        raise WebhookUrlRejected("webhook host uses a non-canonical numeric address")
    return None


def validate_webhook_url(url: object, *, resolver: Resolver | None = None) -> str:
    """Validate an outbound alert URL against SSRF (https only, no credentials, no private/internal targets).

    Checks literal IP hosts and every DNS-resolved address. The resolver is injectable for deterministic tests.
    """
    if not isinstance(url, str) or not url or len(url) > 2048 or url != url.strip() or not url.isascii():
        raise WebhookUrlRejected("webhook URL is malformed")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise WebhookUrlRejected("webhook URL is malformed") from exc
    if parts.scheme != "https":
        raise WebhookUrlRejected("webhook URL must use https://")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise WebhookUrlRejected("webhook URL must not contain credentials")
    if parts.fragment:
        raise WebhookUrlRejected("webhook URL must not contain a fragment")
    if port is not None and not 1 <= port <= 65535:
        raise WebhookUrlRejected("webhook URL port is out of range")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise WebhookUrlRejected("webhook URL must include a host")
    if host in _BLOCKED_HOSTS or host.endswith(".localhost") or host.endswith(".internal") or host.endswith(".local"):
        raise WebhookUrlRejected("webhook host is not allowed")
    literal = _literal_ip(host.strip("[]"))
    if literal is not None:
        if _ip_blocked(literal):
            raise WebhookUrlRejected("webhook host is a private, loopback or reserved address")
        return url
    resolve = resolver or _default_resolver
    try:
        addresses = list(resolve(host))
    except Exception as exc:
        raise WebhookUrlRejected("webhook host could not be resolved") from exc
    if not addresses:
        raise WebhookUrlRejected("webhook host could not be resolved")
    if any(_ip_blocked(addr) for addr in addresses):
        raise WebhookUrlRejected("webhook host resolves to a private, loopback or reserved address")
    return url


def sign_payload(secret: str | bytes, timestamp: int, raw_body: bytes) -> str:
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    mac = hmac.new(key, str(timestamp).encode("ascii") + b"." + raw_body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify_signature(secret: str | bytes, timestamp: int, raw_body: bytes, signature: str) -> bool:
    return hmac.compare_digest(sign_payload(secret, timestamp, raw_body), signature)


@dataclass(frozen=True)
class AlertTarget:
    kind: AlertKind
    url: str
    secret: str | None = None
    chat_id: str | None = None


@dataclass(frozen=True)
class AlertEvent:
    event_type: str
    timestamp: float
    policy_hash: str | None
    details: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "timestamp": self.timestamp,
            "policy_hash": self.policy_hash,
            "details": self.details,
        }


def _summary(event: AlertEvent) -> str:
    detail = ", ".join(f"{k}={v}" for k, v in sorted(event.details.items()) if v is not None)
    return f"GateKeeper alert: {event.event_type}" + (f" ({detail})" if detail else "")


def format_for_target(target: AlertTarget, event: AlertEvent) -> dict[str, Any]:
    if target.kind == "telegram":
        return {"chat_id": target.chat_id, "text": _summary(event), "parse_mode": "HTML"}
    if target.kind == "slack":
        text = _summary(event)
        return {
            "text": text,
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"GateKeeper: {event.event_type}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            ],
        }
    return event.payload()


async def _httpx_transport(url: str, body: bytes, headers: dict[str, str]) -> int:
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        response = await client.post(url, content=body, headers=headers)
        return response.status_code


class AlertDispatcher:
    """Bounded-queue alert dispatcher; enqueueing never blocks or raises into policy evaluation."""

    def __init__(
        self,
        targets: Sequence[AlertTarget] = (),
        *,
        transport: Transport | None = None,
        resolver: Resolver | None = None,
        max_attempts: int = 3,
        base_delay: float = 0.5,
        queue_size: int = 1000,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.resolver = resolver
        self.targets: list[AlertTarget] = []
        for target in targets:
            validate_webhook_url(target.url, resolver=resolver)
            if target.kind == "telegram" and not target.chat_id:
                raise ValueError("telegram target requires chat_id")
            self.targets.append(target)
        self.transport = transport or _httpx_transport
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.clock = clock or time.time
        self._sleep = sleep or asyncio.sleep
        self._queue: asyncio.Queue[AlertEvent] = asyncio.Queue(maxsize=queue_size)
        self._worker: asyncio.Task[None] | None = None
        self.delivered = 0
        self.dropped = 0
        self.attempts: list[tuple[str, int]] = []
        self._milestones: set[tuple[str, int]] = set()

    # -- lifecycle -----------------------------------------------------------------------------------------------------

    def start(self) -> None:
        if self._worker is None and self.targets:
            self._worker = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._worker is not None:
            await self._queue.join()
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    async def drain(self) -> None:
        """Deliver everything queued synchronously (used by tests and shutdown)."""
        while not self._queue.empty():
            event = self._queue.get_nowait()
            try:
                await self._deliver_all(event)
            finally:
                self._queue.task_done()

    # -- enqueue -------------------------------------------------------------------------------------------------------

    def emit(self, event_type: str, policy_hash: str | None, **details: Any) -> bool:
        if not self.targets:
            return False
        event = AlertEvent(event_type, float(self.clock()), policy_hash, details)
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True

    def observe_budget(self, window_name: str, used: int, cap: int, policy_hash: str | None) -> list[int]:
        """Emit budget milestone alerts (50/80/100%), once per (window, milestone) per active crossing."""
        if cap <= 0:
            return []
        fired: list[int] = []
        for milestone in MILESTONES:
            key = (window_name, milestone)
            reached = used * 100 >= milestone * cap
            if reached and key not in self._milestones:
                self._milestones.add(key)
                fired.append(milestone)
                self.emit(
                    "budget_milestone",
                    policy_hash,
                    window=window_name,
                    milestone_pct=milestone,
                    used=used,
                    cap=cap,
                )
            elif not reached and milestone < 100:
                self._milestones.discard(key)
        return fired

    # -- delivery ------------------------------------------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                await self._deliver_all(event)
            except Exception as exc:  # noqa: BLE001 - alerting must never crash the worker
                logger.warning("alert delivery failed: %s", type(exc).__name__)
            finally:
                self._queue.task_done()

    async def _deliver_all(self, event: AlertEvent) -> None:
        for target in self.targets:
            await self._deliver(target, event)

    async def _deliver(self, target: AlertTarget, event: AlertEvent) -> bool:
        body = json.dumps(format_for_target(target, event), sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if target.kind == "webhook" and target.secret:
            ts = int(self.clock())
            headers["X-GateKeeper-Timestamp"] = str(ts)
            headers["X-GateKeeper-Signature"] = sign_payload(target.secret, ts, body)
        for attempt in range(self.max_attempts):
            status: int | None = None
            try:
                # Re-validate right before sending to narrow DNS-rebinding exposure.
                validate_webhook_url(target.url, resolver=self.resolver)
                status = await self.transport(target.url, body, headers)
            except WebhookUrlRejected:
                self.dropped += 1
                return False
            except Exception:  # noqa: BLE001 - network errors are retried
                status = None
            self.attempts.append((target.kind, attempt + 1))
            if status is not None and 200 <= status < 300:
                self.delivered += 1
                return True
            retryable = status is None or status >= 500 or status == 429
            if not retryable or attempt == self.max_attempts - 1:
                break
            await self._sleep(self.base_delay * (2**attempt))
        self.dropped += 1
        return False
