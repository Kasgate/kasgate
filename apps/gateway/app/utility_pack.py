"""Five self-hosted directory utility pack endpoints under GET /internal/feeds/*.

* /url-screenshot - headless Chromium PNG or PDF render isolated behind a local SSRF-enforcing proxy.
* /pdf-to-markdown - SSRF-safe PDF fetch, text extraction, table detection, and metadata parsing.
* /domain-security - IP-pinned TLS certificate inspection, HTTPS security headers audit, and SPF/DMARC/DKIM checks.
* /rss-to-json - XXE-safe RSS 2.0, Atom 1.0, and RDF/RSS 1.0 feed normalizer.
* /web-metadata - HTML metadata, OpenGraph, Twitter cards, JSON-LD, robots.txt, and sitemap.xml extractor.

Every route requires the shared X-KasGate-Feed-Secret header and answers 404 without it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import ssl
import tempfile
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urljoin, urlsplit

import defusedxml.ElementTree as DefusedET
import httpx
from cryptography import x509
from cryptography.x509.oid import ExtensionOID
from defusedxml.common import DefusedXmlException
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from redis.asyncio import Redis

from app.deps import get_http_client, get_redis
from app.feeds import require_feed_secret
from app.schemas import _BLOCKED_UPSTREAM_SUFFIXES, is_forbidden_ip
from app.security import UpstreamBlockedError, resolve_public_address
from app.utility_feeds import (
    URL_MAX_LENGTH,
    USER_AGENT,
    UrlFetchError,
    _cache_get,
    _cache_set,
    _digest,
    _doh_query,
    normalize_domain,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

# ---------------------------------------------------------------- built-in catalog metadata

BUILTIN_DIRECTORY_CATEGORIES: dict[str, str] = {
    "gatekeeper": "kaspa",
    "kaspa-network": "kaspa",
    "kaspa-address": "kaspa",
    "kaspa-tx": "kaspa",
    "kas-price": "market-data",
    "crypto-prices": "market-data",
    "url-to-markdown": "web-tools",
    "url-screenshot": "web-tools",
    "pdf-to-markdown": "web-tools",
    "rss-to-json": "web-tools",
    "web-metadata": "web-tools",
    "dns-whois": "network-security",
    "domain-security": "network-security",
    "weather": "utilities",
}

UTILITY_PACK_DEFAULT_PRICE_SOMPI = 60_000_000


class UtilityPackCatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str
    name: str
    category: str
    description: str
    price_sompi: int
    agent_roles: tuple[str, ...]
    feed_path: str


DIRECTORY_UTILITY_PACK_CATALOG: tuple[UtilityPackCatalogItem, ...] = (
    UtilityPackCatalogItem(
        slug="url-screenshot",
        name="URL Screenshot & PDF Render",
        category="web-tools",
        description=(
            "Render a public web page to a PNG screenshot or PDF document using headless Chromium "
            "behind a local strict SSRF proxy. Query params: url (required), format (png|pdf), "
            "width (320..1920), height (240..1920), full_page (true|false)."
        ),
        price_sompi=UTILITY_PACK_DEFAULT_PRICE_SOMPI,
        agent_roles=("scraping", "research", "media"),
        feed_path="/internal/feeds/url-screenshot",
    ),
    UtilityPackCatalogItem(
        slug="pdf-to-markdown",
        name="PDF to Markdown & Table Extractor",
        category="web-tools",
        description=(
            "Fetch a public PDF document and extract clean Markdown, structured tables, and document "
            "metadata with strict size, page, and timeout guards. Query params: url (required), "
            "max_pages (1..50, default 25)."
        ),
        price_sompi=UTILITY_PACK_DEFAULT_PRICE_SOMPI,
        agent_roles=("research", "data", "scraping"),
        feed_path="/internal/feeds/pdf-to-markdown",
    ),
    UtilityPackCatalogItem(
        slug="domain-security",
        name="Domain Security & TLS Audit",
        category="network-security",
        description=(
            "Audit a public domain with pinned IP TLS certificate inspection, HTTPS security header "
            "checks, and SPF, DMARC, and optional DKIM DNS TXT verification. Query params: "
            "domain (required), dkim_selector (optional)."
        ),
        price_sompi=UTILITY_PACK_DEFAULT_PRICE_SOMPI,
        agent_roles=("research", "data"),
        feed_path="/internal/feeds/domain-security",
    ),
    UtilityPackCatalogItem(
        slug="rss-to-json",
        name="RSS & Atom Feed Normalizer",
        category="web-tools",
        description=(
            "Fetch and normalize RSS 2.0, Atom 1.0, and RDF/RSS 1.0 feeds into clean structured JSON "
            "using safe XML parsing. Query params: url (required), limit (1..50, default 20)."
        ),
        price_sompi=UTILITY_PACK_DEFAULT_PRICE_SOMPI,
        agent_roles=("research", "data", "scraping"),
        feed_path="/internal/feeds/rss-to-json",
    ),
    UtilityPackCatalogItem(
        slug="web-metadata",
        name="Structured Metadata & Sitemap Extractor",
        category="web-tools",
        description=(
            "Extract HTML title, description, canonical link, OpenGraph, Twitter cards, JSON-LD, "
            "robots.txt rules, and sitemap.xml URLs from a public web page. Query params: "
            "url (required), include_sitemap (true|false), max_sitemap_urls (1..200, default 50)."
        ),
        price_sompi=UTILITY_PACK_DEFAULT_PRICE_SOMPI,
        agent_roles=("research", "scraping", "data"),
        feed_path="/internal/feeds/web-metadata",
    ),
)

# ---------------------------------------------------------------- limits & constants

_ALLOWED_PORTS = frozenset({80, 443})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
PACK_MAX_REDIRECTS = 5
PACK_CONNECT_TIMEOUT_SECONDS = 5.0
PACK_READ_TIMEOUT_SECONDS = 10.0
PACK_TOTAL_TIMEOUT_SECONDS = 15.0

# url-screenshot
SCREENSHOT_TIMEOUT_SECONDS = 20.0
SCREENSHOT_MAX_OUTPUT_BYTES = 10 * 1024 * 1024
SCREENSHOT_CACHE_TTL_SECONDS = 60
PROXY_CONNECT_TIMEOUT_SECONDS = 5.0
PROXY_IDLE_TIMEOUT_SECONDS = 15.0

# pdf-to-markdown
PDF_MAX_BYTES = 10 * 1024 * 1024
PDF_MAX_TEXT_BYTES = 512 * 1024
PDF_MAX_TABLE_ROWS = 500
PDF_PARSE_TIMEOUT_SECONDS = 10.0
PDF_CACHE_TTL_SECONDS = 120

# domain-security
TLS_TIMEOUT_SECONDS = 8.0
DOMAIN_SECURITY_CACHE_TTL_SECONDS = 120
_DKIM_SELECTOR_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9_-]{0,61}[a-zA-Z0-9])?$")
_SECURITY_HEADER_NAMES: tuple[str, ...] = (
    "strict-transport-security",
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
    "permissions-policy",
)

# rss-to-json
RSS_MAX_WIRE_BYTES = 2 * 1024 * 1024
RSS_MAX_BODY_BYTES = 4 * 1024 * 1024
RSS_CACHE_TTL_SECONDS = 120

# web-metadata
METADATA_MAX_WIRE_BYTES = 2 * 1024 * 1024
METADATA_MAX_BODY_BYTES = 2 * 1024 * 1024
ROBOTS_MAX_BYTES = 256 * 1024
SITEMAP_MAX_WIRE_BYTES = 2 * 1024 * 1024
SITEMAP_MAX_BODY_BYTES = 4 * 1024 * 1024
SITEMAP_MAX_CHILD_FETCHES = 3
METADATA_MAX_META_KEYS = 50
METADATA_MAX_JSON_LD_BLOCKS = 20
METADATA_MAX_JSON_LD_BYTES = 64 * 1024
METADATA_CACHE_TTL_SECONDS = 120


def _error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


# ---------------------------------------------------------------- hardened SSRF + zip-bomb fetch


@dataclass(frozen=True)
class FetchedResource:
    final_url: str
    resolved_ip: str
    status_code: int
    headers: dict[str, str]
    body: bytes
    content_type: str


def validate_strict_public_url(url: str) -> tuple[str, int]:
    """Validate http(s) URL with strict host, no credentials, standard port 80/443, and public IP checks."""
    if not url or len(url) > URL_MAX_LENGTH or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in url):
        raise UrlFetchError(422, "url must be a printable ASCII http(s) URL of at most 2048 characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UrlFetchError(422, "url is not a valid URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise UrlFetchError(422, "url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise UrlFetchError(422, "url may not contain credentials")
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
    if effective_port not in _ALLOWED_PORTS:
        raise UrlFetchError(422, "url port must be 80 or 443")
    host = (parts.hostname or "").strip("[]").rstrip(".").lower()
    if not host:
        raise UrlFetchError(422, "url must include a host")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(_BLOCKED_UPSTREAM_SUFFIXES):
        raise UrlFetchError(422, "url may not target a local host")
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        if "." not in host:
            raise UrlFetchError(422, "url must use a fully qualified domain name") from None
    else:
        if is_forbidden_ip(ip):
            raise UrlFetchError(422, "url may not target a private or reserved IP")
    return host, effective_port


async def ensure_strict_public_target(url: str) -> str:
    """Run static URL checks and DNS resolution, returning the pinned public IP."""
    host, port = validate_strict_public_url(url)
    try:
        return await resolve_public_address(host, port)
    except UpstreamBlockedError as exc:
        raise UrlFetchError(422, "url must resolve to a public address") from exc


async def _iter_raw_chunks(response: httpx.Response) -> Any:
    if response.is_stream_consumed:
        raw = response.content
        if raw:
            yield raw
        return
    async for chunk in response.aiter_raw():
        yield chunk


async def _read_bounded_with_decompression(
    response: httpx.Response,
    *,
    max_wire_bytes: int,
    max_body_bytes: int,
    allow_truncation: bool = False,
) -> bytes:
    """Read raw wire bytes and incrementally decompress gzip/deflate with strict caps on both."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in {"", "identity", "gzip", "x-gzip", "deflate"}:
        raise UrlFetchError(502, "upstream returned an unsupported content encoding")

    wire_total = 0
    decoded_total = 0
    chunks: list[bytes] = []

    decompressor: Any | None = None
    if encoding in {"gzip", "x-gzip"}:
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj(zlib.MAX_WBITS)

    try:
        async for raw_chunk in _iter_raw_chunks(response):
            if not raw_chunk:
                continue
            wire_total += len(raw_chunk)
            if wire_total > max_wire_bytes:
                if allow_truncation:
                    break
                raise UrlFetchError(422, "response exceeds the maximum compressed byte limit")

            if decompressor is None:
                decoded_total += len(raw_chunk)
                if decoded_total > max_body_bytes:
                    if allow_truncation:
                        overflow = decoded_total - max_body_bytes
                        keep = len(raw_chunk) - overflow
                        if keep > 0:
                            chunks.append(raw_chunk[:keep])
                        break
                    raise UrlFetchError(422, "response exceeds the maximum size limit")
                chunks.append(raw_chunk)
            else:
                remaining = max_body_bytes - decoded_total
                try:
                    out = decompressor.decompress(raw_chunk, remaining + 1)
                except zlib.error:
                    if encoding == "deflate" and decoded_total == 0:
                        decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                        out = decompressor.decompress(raw_chunk, remaining + 1)
                    else:
                        raise
                decoded_total += len(out)
                if decoded_total > max_body_bytes or decompressor.unconsumed_tail:
                    if allow_truncation:
                        overflow = max(0, decoded_total - max_body_bytes)
                        keep = len(out) - overflow
                        if keep > 0:
                            chunks.append(out[:keep])
                        break
                    raise UrlFetchError(422, "response exceeds the maximum decompressed size limit")
                if out:
                    chunks.append(out)

        if decompressor is not None and not allow_truncation:
            remaining = max_body_bytes - decoded_total
            tail = decompressor.flush(remaining + 1)
            decoded_total += len(tail)
            if decoded_total > max_body_bytes:
                raise UrlFetchError(422, "response exceeds the maximum decompressed size limit")
            if tail:
                chunks.append(tail)
    except zlib.error as exc:
        raise UrlFetchError(502, "upstream returned malformed compressed data") from exc

    return b"".join(chunks)


async def fetch_public_resource(
    client: httpx.AsyncClient,
    url: str,
    *,
    accept: str = "*/*",
    max_wire_bytes: int = 2 * 1024 * 1024,
    max_body_bytes: int = 2 * 1024 * 1024,
    max_redirects: int = PACK_MAX_REDIRECTS,
    total_timeout: float = PACK_TOTAL_TIMEOUT_SECONDS,
    allow_truncation: bool = False,
) -> FetchedResource:
    """Fetch a public HTTP(S) resource with SSRF validation, IP pinning, manual redirects, and zip-bomb caps."""
    current = url.strip()
    hop = 0
    seen: set[str] = set()
    timeout = httpx.Timeout(
        total_timeout,
        connect=PACK_CONNECT_TIMEOUT_SECONDS,
        read=PACK_READ_TIMEOUT_SECONDS,
    )
    try:
        async with asyncio.timeout(total_timeout):
            for hop in range(max_redirects + 1):
                if current in seen:
                    raise UrlFetchError(422, "url entered a redirect loop")
                seen.add(current)
                resolved_ip = await ensure_strict_public_target(current)
                request = client.build_request(
                    "GET",
                    current,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": accept,
                        "Accept-Encoding": "gzip, deflate, identity",
                    },
                    timeout=timeout,
                )
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.status_code in _REDIRECT_STATUSES and response.headers.get("location"):
                        if hop == max_redirects:
                            raise UrlFetchError(422, f"url redirected more than {max_redirects} times")
                        try:
                            current = urljoin(current, response.headers["location"].strip())
                        except ValueError as exc:
                            raise UrlFetchError(502, "upstream redirected to an invalid location") from exc
                        continue
                    if response.status_code >= 400:
                        raise UrlFetchError(502, f"upstream answered with HTTP {response.status_code}")
                    if 300 <= response.status_code < 400:
                        raise UrlFetchError(502, "upstream answered with a redirect without a location")
                    declared = response.headers.get("content-length")
                    if (
                        not allow_truncation
                        and declared is not None
                        and declared.isdigit()
                        and int(declared) > max_wire_bytes
                    ):
                        raise UrlFetchError(422, "response exceeds the maximum size limit")
                    body = await _read_bounded_with_decompression(
                        response,
                        max_wire_bytes=max_wire_bytes,
                        max_body_bytes=max_body_bytes,
                        allow_truncation=allow_truncation,
                    )
                    headers = {k.lower(): v for k, v in response.headers.items()}
                    return FetchedResource(
                        final_url=current,
                        resolved_ip=resolved_ip,
                        status_code=response.status_code,
                        headers=headers,
                        body=body,
                        content_type=headers.get("content-type", ""),
                    )
                finally:
                    await response.aclose()
    except UrlFetchError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise UrlFetchError(504, "upstream did not answer in time") from exc
    except (httpx.InvalidURL, ValueError) as exc:
        raise UrlFetchError(422 if hop == 0 else 502, "url is not a valid URL") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise UrlFetchError(502, "upstream could not be fetched") from exc
    raise UrlFetchError(422, f"url redirected more than {max_redirects} times")


# ---------------------------------------------------------------- url-screenshot: SSRF-enforcing local proxy


class SsrfEnforcingProxy:
    """Local HTTP/CONNECT proxy bound to 127.0.0.1:0 that enforces SSRF rules and IP pinning for Chromium."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.blocked_targets: list[str] = []
        self.allowed_targets: list[tuple[str, int, str]] = []

    async def __aenter__(self) -> SsrfEnforcingProxy:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _validate_host_port(self, host: str, port: int) -> str:
        if port not in _ALLOWED_PORTS:
            raise UrlFetchError(403, "port is not allowed")
        scheme = "https" if port == 443 else "http"
        bracketed = f"[{host}]" if ":" in host and not host.startswith("[") else host
        url = f"{scheme}://{bracketed}:{port}/"
        return await ensure_strict_public_target(url)

    @staticmethod
    async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await asyncio.wait_for(reader.read(65536), timeout=PROXY_IDLE_TIMEOUT_SECONDS)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (TimeoutError, OSError, asyncio.CancelledError):
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()

    async def _send_error(self, writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        body = f"{status} {reason}\n".encode("ascii")
        response = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: text/plain\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(response)
        with contextlib.suppress(OSError):
            await writer.drain()

    @staticmethod
    def _parse_authority(authority: str) -> tuple[str, int]:
        if authority.startswith("["):
            end = authority.find("]")
            if end == -1:
                raise ValueError("malformed IPv6 authority")
            host = authority[1:end]
            rest = authority[end + 1 :]
            if not rest.startswith(":"):
                raise ValueError("missing port")
            port = int(rest[1:])
        else:
            host, sep, port_str = authority.rpartition(":")
            if not sep or not host:
                raise ValueError("missing port")
            port = int(port_str)
        return host.strip().lower(), port

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=PROXY_CONNECT_TIMEOUT_SECONDS)
            head_text = raw_head.decode("iso-8859-1")
            lines = head_text.split("\r\n")
            if not lines or not lines[0]:
                await self._send_error(writer, 400, "Bad Request")
                return
            parts = lines[0].split(" ")
            if len(parts) != 3:
                await self._send_error(writer, 400, "Bad Request")
                return
            method, target, version = parts

            if method.upper() == "CONNECT":
                try:
                    host, port = self._parse_authority(target)
                except ValueError:
                    await self._send_error(writer, 400, "Bad Request")
                    return
                try:
                    pinned_ip = await self._validate_host_port(host, port)
                except UrlFetchError:
                    self.blocked_targets.append(target)
                    await self._send_error(writer, 403, "Forbidden")
                    return
                self.allowed_targets.append((host, port, pinned_ip))
                try:
                    upstream_reader, uw = await asyncio.wait_for(
                        asyncio.open_connection(pinned_ip, port),
                        timeout=PROXY_CONNECT_TIMEOUT_SECONDS,
                    )
                    upstream_writer = uw
                except (TimeoutError, OSError):
                    await self._send_error(writer, 502, "Bad Gateway")
                    return
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                t1 = asyncio.create_task(self._relay(reader, uw))
                t2 = asyncio.create_task(self._relay(upstream_reader, writer))
                await asyncio.gather(t1, t2, return_exceptions=True)
                return

            # Plain HTTP proxy request
            try:
                pinned_ip = await ensure_strict_public_target(target)
                url_parts = urlsplit(target)
                host = (url_parts.hostname or "").strip("[]").lower()
                port = url_parts.port if url_parts.port is not None else _DEFAULT_PORTS[url_parts.scheme.lower()]
            except (UrlFetchError, ValueError, KeyError):
                self.blocked_targets.append(target)
                await self._send_error(writer, 403, "Forbidden")
                return

            self.allowed_targets.append((host, port, pinned_ip))
            path = url_parts.path or "/"
            if url_parts.query:
                path = f"{path}?{url_parts.query}"
            filtered_headers = [
                line
                for line in lines[1:]
                if line
                and not line.lower().startswith("proxy-connection:")
                and not line.lower().startswith("connection:")
            ]
            # Force a single request per upstream connection so the relay ends when the upstream closes.
            filtered_headers.append("Connection: close")
            rebuilt = f"{method} {path} {version}\r\n" + "\r\n".join(filtered_headers) + "\r\n\r\n"
            try:
                upstream_reader, uw = await asyncio.wait_for(
                    asyncio.open_connection(pinned_ip, port),
                    timeout=PROXY_CONNECT_TIMEOUT_SECONDS,
                )
                upstream_writer = uw
            except (TimeoutError, OSError):
                await self._send_error(writer, 502, "Bad Gateway")
                return
            uw.write(rebuilt.encode("iso-8859-1"))
            await uw.drain()
            t1 = asyncio.create_task(self._relay(reader, uw))
            t2 = asyncio.create_task(self._relay(upstream_reader, writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        finally:
            if upstream_writer is not None:
                with contextlib.suppress(OSError):
                    upstream_writer.close()
            with contextlib.suppress(OSError):
                writer.close()


# ---------------------------------------------------------------- url-screenshot endpoint


class UrlScreenshotFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    format: Literal["png", "pdf"]
    content_type: str
    width: int
    height: int
    bytes: int
    sha256: str
    data_base64: str
    fetched_at: datetime


def _find_chromium_binary() -> str | None:
    env_bin = os.environ.get("CHROMIUM_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    for name in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


PROCESS_REAP_TIMEOUT_SECONDS = 5.0


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Send SIGKILL to the process group led by proc and reap it with a bounded, cancellation safe wait."""
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    waiter = asyncio.ensure_future(proc.wait())
    try:
        await asyncio.wait_for(asyncio.shield(waiter), timeout=PROCESS_REAP_TIMEOUT_SECONDS)
    except TimeoutError:
        waiter.cancel()
    except asyncio.CancelledError:
        # The caller was cancelled again while reaping; the shielded wait keeps running in the background.
        pass
    except Exception:
        logger.warning("failed to reap headless browser process", exc_info=True)


async def _render_with_chromium(
    url: str,
    *,
    fmt: Literal["png", "pdf"],
    width: int,
    height: int,
    full_page: bool,
    proxy_port: int,
    timeout_seconds: float = SCREENSHOT_TIMEOUT_SECONDS,
) -> bytes:
    """Invoke headless Chromium pointed at our local SSRF-enforcing proxy."""
    binary = _find_chromium_binary()
    if binary is None:
        raise UrlFetchError(503, "headless browser is not available on this host")

    with tempfile.TemporaryDirectory(prefix="kasgate-shot-") as tmpdir:
        profile_dir = Path(tmpdir) / "profile"
        out_path = Path(tmpdir) / (f"output.{fmt}")
        effective_height = min(height * 3, 4096) if full_page and fmt == "png" else height
        args: list[str] = [
            binary,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--no-first-run",
            "--mute-audio",
            "--hide-scrollbars",
            f"--proxy-server=http://127.0.0.1:{proxy_port}",
            "--proxy-bypass-list=<-loopback>",
            f"--window-size={width},{effective_height}",
            f"--user-data-dir={profile_dir}",
            "--virtual-time-budget=3000",
        ]
        if fmt == "pdf":
            args.extend([f"--print-to-pdf={out_path}", "--no-pdf-header-footer"])
        else:
            args.append(f"--screenshot={out_path}")
        args.append(url)

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            try:
                async with asyncio.timeout(timeout_seconds):
                    await proc.communicate()
            except TimeoutError as exc:
                raise UrlFetchError(504, "headless browser render timed out") from exc
        finally:
            # Always reap the whole process group when Chromium is still running: on timeout, on task
            # cancellation (for example a disconnected caller), and on any other failure. Cancellation and
            # every non timeout exception propagate unchanged after cleanup.
            if proc.returncode is None:
                await _kill_process_group(proc)

        if proc.returncode != 0 or not out_path.exists():
            raise UrlFetchError(502, "headless browser failed to render page")
        size = out_path.stat().st_size
        if size == 0:
            raise UrlFetchError(502, "headless browser produced an empty output")
        if size > SCREENSHOT_MAX_OUTPUT_BYTES:
            raise UrlFetchError(422, "rendered output exceeds the 10 MiB size limit")
        return out_path.read_bytes()


RenderFn = Callable[..., Awaitable[bytes]]


async def capture_url_screenshot(
    url: str,
    *,
    fmt: Literal["png", "pdf"] = "png",
    width: int = 1280,
    height: int = 800,
    full_page: bool = False,
    renderer: RenderFn | None = None,
) -> UrlScreenshotFeed:
    clean_url = url.strip()
    await ensure_strict_public_target(clean_url)
    render_fn = renderer or _render_with_chromium
    async with SsrfEnforcingProxy() as proxy:
        raw = await render_fn(
            clean_url,
            fmt=fmt,
            width=width,
            height=height,
            full_page=full_page,
            proxy_port=proxy.port,
        )
    if len(raw) == 0:
        raise UrlFetchError(502, "rendered output is empty")
    if len(raw) > SCREENSHOT_MAX_OUTPUT_BYTES:
        raise UrlFetchError(422, "rendered output exceeds the 10 MiB size limit")
    content_type = "application/pdf" if fmt == "pdf" else "image/png"
    return UrlScreenshotFeed(
        url=clean_url,
        final_url=clean_url,
        format=fmt,
        content_type=content_type,
        width=width,
        height=height,
        bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        data_base64=base64.b64encode(raw).decode("ascii"),
        fetched_at=datetime.now(UTC),
    )


@router.get("/url-screenshot", response_model=UrlScreenshotFeed, dependencies=[Depends(require_feed_secret)])
async def url_screenshot(
    redis: Annotated[Redis, Depends(get_redis)],
    url: Annotated[str, Query(max_length=URL_MAX_LENGTH)],
    format: Annotated[Literal["png", "pdf"], Query()] = "png",
    width: Annotated[int, Query(ge=320, le=1920)] = 1280,
    height: Annotated[int, Query(ge=240, le=1920)] = 800,
    full_page: Annotated[bool, Query()] = False,
) -> UrlScreenshotFeed:
    clean = url.strip()
    try:
        validate_strict_public_url(clean)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    cache_key = f"kasgate:feed:url-screenshot:v1:{_digest(f'{clean}|{format}|{width}|{height}|{full_page}')}"
    cached = await _cache_get(redis, cache_key, UrlScreenshotFeed)
    if cached is not None:
        return cached
    try:
        result = await capture_url_screenshot(
            clean,
            fmt=format,
            width=width,
            height=height,
            full_page=full_page,
        )
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    await _cache_set(redis, cache_key, result, SCREENSHOT_CACHE_TTL_SECONDS)
    return result


# ---------------------------------------------------------------- pdf-to-markdown endpoint


class PdfTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    page: int
    headers: list[str]
    rows: list[list[str]]


class PdfMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str | None = None
    author: str | None = None
    subject: str | None = None
    creator: str | None = None
    producer: str | None = None
    creation_date: str | None = None


class PdfToMarkdownFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    page_count: int
    pages_extracted: int
    truncated: bool
    markdown: str
    tables: list[PdfTable]
    metadata: PdfMetadata
    fetched_at: datetime


def _clean_pdf_str(value: object, max_len: int = 500) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split()).strip()
    return text[:max_len] if text else None


def _extract_tables_from_page_text(page_num: int, text: str, max_rows: int) -> list[PdfTable]:
    """Detect simple pipe-delimited or multi-space-aligned tables from extracted page text."""
    tables: list[PdfTable] = []
    lines = text.splitlines()
    current_rows: list[list[str]] = []
    expected_cols = 0

    def _flush() -> None:
        nonlocal current_rows, expected_cols
        if len(current_rows) >= 2:
            tables.append(PdfTable(page=page_num, headers=current_rows[0], rows=current_rows[1:max_rows]))
        current_rows = []
        expected_cols = 0

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            _flush()
            continue
        cells: list[str]
        if "|" in stripped and stripped.count("|") >= 1:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= {"-", ":", " "} for c in cells if c):
                continue
        else:
            cells = [c.strip() for c in re.split(r"\s{2,}|\t+", stripped) if c.strip()]
        if len(cells) >= 2:
            if expected_cols == 0:
                expected_cols = len(cells)
                current_rows = [cells]
            elif len(cells) == expected_cols and len(current_rows) < max_rows:
                current_rows.append(cells)
            else:
                _flush()
                expected_cols = len(cells)
                current_rows = [cells]
        else:
            _flush()
    _flush()
    return tables


def _parse_pdf_sync(
    body: bytes,
    *,
    max_pages: int,
    max_text_bytes: int = PDF_MAX_TEXT_BYTES,
) -> tuple[int, int, bool, str, list[PdfTable], PdfMetadata]:
    import io

    if not body.startswith(b"%PDF-"):
        raise UrlFetchError(422, "url did not return a valid PDF document")
    try:
        reader = PdfReader(io.BytesIO(body), strict=False)
        if reader.is_encrypted:
            raise UrlFetchError(422, "encrypted PDF documents are not supported")
        page_count = len(reader.pages)
    except UrlFetchError:
        raise
    except (PdfReadError, ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
        raise UrlFetchError(422, "PDF document could not be parsed") from exc

    raw_meta = reader.metadata
    metadata = PdfMetadata(
        title=_clean_pdf_str(getattr(raw_meta, "title", None)) if raw_meta else None,
        author=_clean_pdf_str(getattr(raw_meta, "author", None)) if raw_meta else None,
        subject=_clean_pdf_str(getattr(raw_meta, "subject", None)) if raw_meta else None,
        creator=_clean_pdf_str(getattr(raw_meta, "creator", None)) if raw_meta else None,
        producer=_clean_pdf_str(getattr(raw_meta, "producer", None)) if raw_meta else None,
        creation_date=_clean_pdf_str(getattr(raw_meta, "creation_date_raw", None)) if raw_meta else None,
    )

    pages_to_read = min(page_count, max_pages)
    truncated = page_count > max_pages
    sections: list[str] = []
    tables: list[PdfTable] = []
    total_text_bytes = 0
    total_table_rows = 0
    pages_extracted = 0

    for idx in range(pages_to_read):
        try:
            page_text = reader.pages[idx].extract_text() or ""
        except (PdfReadError, ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
            raise UrlFetchError(422, f"failed to extract text from PDF page {idx + 1}") from exc
        cleaned = page_text.strip()
        heading = f"## Page {idx + 1}\n\n{cleaned}" if cleaned else f"## Page {idx + 1}"
        encoded = heading.encode("utf-8", errors="replace")
        if total_text_bytes + len(encoded) > max_text_bytes:
            room = max(0, max_text_bytes - total_text_bytes)
            if room > 0:
                sections.append(encoded[:room].decode("utf-8", errors="ignore").rstrip())
                pages_extracted += 1
            truncated = True
            break
        sections.append(heading)
        total_text_bytes += len(encoded)
        pages_extracted += 1

        if total_table_rows < PDF_MAX_TABLE_ROWS and cleaned:
            remaining_rows = PDF_MAX_TABLE_ROWS - total_table_rows
            page_tables = _extract_tables_from_page_text(idx + 1, cleaned, remaining_rows)
            for tbl in page_tables:
                tables.append(tbl)
                total_table_rows += len(tbl.rows) + 1
                if total_table_rows >= PDF_MAX_TABLE_ROWS:
                    break

    markdown = "\n\n".join(sections).strip()
    return page_count, pages_extracted, truncated, markdown, tables, metadata


async def fetch_pdf_to_markdown(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_pages: int = 25,
) -> PdfToMarkdownFeed:
    clean = url.strip()
    resource = await fetch_public_resource(
        client,
        clean,
        accept="application/pdf,*/*;q=0.1",
        max_wire_bytes=PDF_MAX_BYTES,
        max_body_bytes=PDF_MAX_BYTES,
    )
    try:
        async with asyncio.timeout(PDF_PARSE_TIMEOUT_SECONDS):
            page_count, pages_extracted, truncated, markdown, tables, metadata = await asyncio.to_thread(
                _parse_pdf_sync, resource.body, max_pages=max_pages
            )
    except TimeoutError as exc:
        raise UrlFetchError(504, "PDF extraction timed out") from exc
    return PdfToMarkdownFeed(
        url=clean,
        final_url=resource.final_url,
        page_count=page_count,
        pages_extracted=pages_extracted,
        truncated=truncated,
        markdown=markdown,
        tables=tables,
        metadata=metadata,
        fetched_at=datetime.now(UTC),
    )


@router.get("/pdf-to-markdown", response_model=PdfToMarkdownFeed, dependencies=[Depends(require_feed_secret)])
async def pdf_to_markdown(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    url: Annotated[str, Query(max_length=URL_MAX_LENGTH)],
    max_pages: Annotated[int, Query(ge=1, le=50)] = 25,
) -> PdfToMarkdownFeed:
    clean = url.strip()
    try:
        validate_strict_public_url(clean)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    cache_key = f"kasgate:feed:pdf-to-markdown:v1:{_digest(f'{clean}|{max_pages}')}"
    cached = await _cache_get(redis, cache_key, PdfToMarkdownFeed)
    if cached is not None:
        return cached
    try:
        feed = await fetch_pdf_to_markdown(client, clean, max_pages=max_pages)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    await _cache_set(redis, cache_key, feed, PDF_CACHE_TTL_SECONDS)
    return feed


# ---------------------------------------------------------------- domain-security endpoint


class TlsAudit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verified: bool
    subject: str | None = None
    issuer: str | None = None
    sans: list[str] = []
    not_before: datetime | None = None
    not_after: datetime | None = None
    days_until_expiry: int | None = None
    tls_version: str | None = None
    expired: bool | None = None
    error: str | None = None


class SecurityHeadersAudit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    final_url: str | None = None
    status_code: int | None = None
    strict_transport_security: str | None = None
    content_security_policy: str | None = None
    x_frame_options: str | None = None
    x_content_type_options: str | None = None
    referrer_policy: str | None = None
    permissions_policy: str | None = None
    error: str | None = None


class DnsAuthRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    present: bool
    records: list[str] = []


class DnsAuthAudit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    spf: DnsAuthRecord
    dmarc: DnsAuthRecord
    dkim: DnsAuthRecord | None = None


class DomainSecurityFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain: str
    resolved_ip: str
    tls: TlsAudit
    security_headers: SecurityHeadersAudit
    dns_auth: DnsAuthAudit
    fetched_at: datetime


def _validate_public_domain(raw: str) -> str:
    domain = normalize_domain(raw)
    if domain in {"localhost", "localhost.localdomain"} or domain.endswith(_BLOCKED_UPSTREAM_SUFFIXES):
        raise _error(422, "domain may not target a local or internal host")
    return domain


def _validate_dkim_selector(selector: str | None) -> str | None:
    if selector is None:
        return None
    clean = selector.strip()
    if not clean:
        return None
    if not _DKIM_SELECTOR_RE.fullmatch(clean):
        raise _error(422, "dkim_selector is not a valid DNS label")
    return clean


def _parse_der_cert(der_bytes: bytes, tls_version: str | None, *, verified: bool, error: str | None = None) -> TlsAudit:
    cert = x509.load_der_x509_certificate(der_bytes)
    not_before = cert.not_valid_before_utc
    not_after = cert.not_valid_after_utc
    now = datetime.now(UTC)
    days_until_expiry = int((not_after - now).total_seconds() // 86400)
    expired = now > not_after
    sans: list[str] = []
    with contextlib.suppress(x509.ExtensionNotFound):
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
        if isinstance(ext.value, x509.SubjectAlternativeName):
            sans = [str(name) for name in ext.value.get_values_for_type(x509.DNSName)][:100]
    return TlsAudit(
        verified=verified,
        subject=cert.subject.rfc4514_string()[:500],
        issuer=cert.issuer.rfc4514_string()[:500],
        sans=sans,
        not_before=not_before,
        not_after=not_after,
        days_until_expiry=days_until_expiry,
        tls_version=tls_version,
        expired=expired,
        error=error,
    )


def _inspect_tls_cert_sync(domain: str, pinned_ip: str, timeout: float = TLS_TIMEOUT_SECONDS) -> TlsAudit:
    """Connect directly to pinned_ip:443 with SNI=domain and inspect the peer TLS certificate."""
    family = socket.AF_INET6 if ":" in pinned_ip else socket.AF_INET
    addr: tuple[Any, ...] = (pinned_ip, 443, 0, 0) if family == socket.AF_INET6 else (pinned_ip, 443)
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(addr)
            with ctx.wrap_socket(sock, server_hostname=domain) as tls_sock:
                der = tls_sock.getpeercert(binary_form=True)
                if not der:
                    return TlsAudit(verified=False, error="peer did not present a TLS certificate")
                return _parse_der_cert(der, tls_sock.version(), verified=True)
    except ssl.SSLCertVerificationError as exc:
        return TlsAudit(verified=False, error=f"certificate verification failed: {exc.verify_message}"[:300])
    except (ssl.SSLError, TimeoutError, OSError) as exc:
        return TlsAudit(verified=False, error=f"TLS handshake failed: {type(exc).__name__}"[:300])


async def _inspect_tls_cert(domain: str, pinned_ip: str) -> TlsAudit:
    return await asyncio.to_thread(_inspect_tls_cert_sync, domain, pinned_ip)


def _strip_txt_quotes(value: str) -> str:
    stripped = value.strip()
    if stripped.startswith('"') and stripped.endswith('"') and len(stripped) >= 2:
        # Join adjacent quoted chunks in DNS TXT format: "part1" "part2"
        return stripped[1:-1].replace('" "', "")
    return stripped


async def _lookup_txt_prefix(client: httpx.AsyncClient, name: str, prefix: str) -> DnsAuthRecord:
    try:
        raw_records = await _doh_query(client, name, "TXT")
    except LookupError:
        return DnsAuthRecord(present=False, records=[])
    cleaned = [_strip_txt_quotes(r) for r in raw_records]
    matched = [r[:500] for r in cleaned if r.lower().startswith(prefix.lower())]
    return DnsAuthRecord(present=bool(matched), records=matched[:10])


async def _audit_security_headers(client: httpx.AsyncClient, domain: str) -> SecurityHeadersAudit:
    try:
        res = await fetch_public_resource(
            client,
            f"https://{domain}/",
            accept="text/html,*/*;q=0.1",
            max_wire_bytes=64 * 1024,
            max_body_bytes=64 * 1024,
            allow_truncation=True,
        )
    except UrlFetchError as exc:
        return SecurityHeadersAudit(error=exc.detail)
    values: dict[str, str | None] = {}
    for name in _SECURITY_HEADER_NAMES:
        raw_val = res.headers.get(name)
        values[name] = raw_val[:1000] if raw_val else None
    return SecurityHeadersAudit(
        final_url=res.final_url,
        status_code=res.status_code,
        strict_transport_security=values["strict-transport-security"],
        content_security_policy=values["content-security-policy"],
        x_frame_options=values["x-frame-options"],
        x_content_type_options=values["x-content-type-options"],
        referrer_policy=values["referrer-policy"],
        permissions_policy=values["permissions-policy"],
    )


async def fetch_domain_security(
    client: httpx.AsyncClient,
    domain: str,
    *,
    dkim_selector: str | None = None,
    tls_inspector: Callable[[str, str], Awaitable[TlsAudit]] | None = None,
) -> DomainSecurityFeed:
    clean_domain = _validate_public_domain(domain)
    clean_selector = _validate_dkim_selector(dkim_selector)
    try:
        pinned_ip = await resolve_public_address(clean_domain, 443)
    except UpstreamBlockedError as exc:
        raise _error(422, "domain must resolve to a public address") from exc

    inspector = tls_inspector or _inspect_tls_cert
    tasks: list[Awaitable[Any]] = [
        inspector(clean_domain, pinned_ip),
        _audit_security_headers(client, clean_domain),
        _lookup_txt_prefix(client, clean_domain, "v=spf1"),
        _lookup_txt_prefix(client, f"_dmarc.{clean_domain}", "v=dmarc1"),
    ]
    if clean_selector is not None:
        tasks.append(_lookup_txt_prefix(client, f"{clean_selector}._domainkey.{clean_domain}", "v=dkim1"))

    results = await asyncio.gather(*tasks)
    tls_audit: TlsAudit = results[0]
    headers_audit: SecurityHeadersAudit = results[1]
    spf_audit: DnsAuthRecord = results[2]
    dmarc_audit: DnsAuthRecord = results[3]
    dkim_audit: DnsAuthRecord | None = results[4] if clean_selector is not None else None

    return DomainSecurityFeed(
        domain=clean_domain,
        resolved_ip=pinned_ip,
        tls=tls_audit,
        security_headers=headers_audit,
        dns_auth=DnsAuthAudit(spf=spf_audit, dmarc=dmarc_audit, dkim=dkim_audit),
        fetched_at=datetime.now(UTC),
    )


@router.get("/domain-security", response_model=DomainSecurityFeed, dependencies=[Depends(require_feed_secret)])
async def domain_security(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    domain: Annotated[str, Query(max_length=253)],
    dkim_selector: Annotated[str | None, Query(max_length=63)] = None,
) -> DomainSecurityFeed:
    clean_domain = _validate_public_domain(domain)
    clean_selector = _validate_dkim_selector(dkim_selector)
    cache_key = f"kasgate:feed:domain-security:v1:{_digest(f'{clean_domain}|{clean_selector or ""}')}"
    cached = await _cache_get(redis, cache_key, DomainSecurityFeed)
    if cached is not None:
        return cached
    feed = await fetch_domain_security(client, clean_domain, dkim_selector=clean_selector)
    await _cache_set(redis, cache_key, feed, DOMAIN_SECURITY_CACHE_TTL_SECONDS)
    return feed


# ---------------------------------------------------------------- rss-to-json endpoint


class FeedItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str | None = None
    link: str | None = None
    summary: str | None = None
    published_at: str | None = None
    author: str | None = None
    guid: str | None = None
    categories: list[str] = []


class RssToJsonFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    feed_type: Literal["rss", "atom", "rdf"]
    title: str | None = None
    link: str | None = None
    description: str | None = None
    updated_at: str | None = None
    item_count: int
    items: list[FeedItem]
    fetched_at: datetime


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _child_text(element: Any, *names: str, max_len: int = 4000) -> str | None:
    wanted = {n.lower() for n in names}
    for child in element:
        if _local_tag(str(child.tag)) in wanted:
            text = " ".join((child.text or "").split()).strip()
            if text:
                return text[:max_len]
    return None


def _atom_link(element: Any) -> str | None:
    fallback: str | None = None
    for child in element:
        if _local_tag(str(child.tag)) == "link":
            href = (child.attrib.get("href") or "").strip()
            if not href:
                continue
            rel = (child.attrib.get("rel") or "alternate").lower()
            if rel == "alternate":
                return href[:URL_MAX_LENGTH]
            if fallback is None:
                fallback = href[:URL_MAX_LENGTH]
    return fallback


def parse_feed_xml(
    body: bytes,
    *,
    url: str,
    final_url: str,
    limit: int = 20,
) -> RssToJsonFeed:
    """Parse RSS 2.0, Atom 1.0, or RDF/RSS 1.0 with XXE and billion-laughs protection."""
    try:
        root = DefusedET.fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise UrlFetchError(422, "XML feed contains forbidden DTD or entity declarations") from exc
    except Exception as exc:
        raise UrlFetchError(422, "feed is not valid XML") from exc

    root_tag = _local_tag(str(root.tag))
    items: list[FeedItem] = []

    if root_tag == "rss":
        channel = next((c for c in root if _local_tag(str(c.tag)) == "channel"), None)
        if channel is None:
            raise UrlFetchError(422, "RSS feed is missing a channel element")
        title = _child_text(channel, "title", max_len=500)
        link = _child_text(channel, "link", max_len=URL_MAX_LENGTH)
        description = _child_text(channel, "description", max_len=2000)
        updated_at = _child_text(channel, "lastbuilddate", "pubdate", max_len=120)
        for child in channel:
            if _local_tag(str(child.tag)) != "item":
                continue
            if len(items) >= limit:
                break
            cats = [
                " ".join((c.text or "").split()).strip()[:100]
                for c in child
                if _local_tag(str(c.tag)) == "category" and (c.text or "").strip()
            ][:20]
            items.append(
                FeedItem(
                    title=_child_text(child, "title", max_len=500),
                    link=_child_text(child, "link", max_len=URL_MAX_LENGTH),
                    summary=_child_text(child, "description", "encoded", max_len=4000),
                    published_at=_child_text(child, "pubdate", "date", max_len=120),
                    author=_child_text(child, "author", "creator", max_len=200),
                    guid=_child_text(child, "guid", max_len=500),
                    categories=cats,
                )
            )
        return RssToJsonFeed(
            url=url,
            final_url=final_url,
            feed_type="rss",
            title=title,
            link=link,
            description=description,
            updated_at=updated_at,
            item_count=len(items),
            items=items,
            fetched_at=datetime.now(UTC),
        )

    if root_tag == "feed":
        title = _child_text(root, "title", max_len=500)
        link = _atom_link(root)
        description = _child_text(root, "subtitle", "tagline", max_len=2000)
        updated_at = _child_text(root, "updated", "modified", max_len=120)
        for child in root:
            if _local_tag(str(child.tag)) != "entry":
                continue
            if len(items) >= limit:
                break
            author: str | None = None
            for sub in child:
                if _local_tag(str(sub.tag)) == "author":
                    author = _child_text(sub, "name", "email", max_len=200)
                    break
            cats = [
                (c.attrib.get("term") or c.attrib.get("label") or "").strip()[:100]
                for c in child
                if _local_tag(str(c.tag)) == "category"
                and (c.attrib.get("term") or c.attrib.get("label") or "").strip()
            ][:20]
            items.append(
                FeedItem(
                    title=_child_text(child, "title", max_len=500),
                    link=_atom_link(child),
                    summary=_child_text(child, "summary", "content", max_len=4000),
                    published_at=_child_text(child, "published", "updated", max_len=120),
                    author=author,
                    guid=_child_text(child, "id", max_len=500),
                    categories=cats,
                )
            )
        return RssToJsonFeed(
            url=url,
            final_url=final_url,
            feed_type="atom",
            title=title,
            link=link,
            description=description,
            updated_at=updated_at,
            item_count=len(items),
            items=items,
            fetched_at=datetime.now(UTC),
        )

    if root_tag == "rdf":
        channel = next((c for c in root if _local_tag(str(c.tag)) == "channel"), None)
        title = _child_text(channel, "title", max_len=500) if channel is not None else None
        link = _child_text(channel, "link", max_len=URL_MAX_LENGTH) if channel is not None else None
        description = _child_text(channel, "description", max_len=2000) if channel is not None else None
        updated_at = _child_text(channel, "date", max_len=120) if channel is not None else None
        for child in root:
            if _local_tag(str(child.tag)) != "item":
                continue
            if len(items) >= limit:
                break
            about = child.attrib.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about") or _child_text(
                child, "link", max_len=500
            )
            items.append(
                FeedItem(
                    title=_child_text(child, "title", max_len=500),
                    link=_child_text(child, "link", max_len=URL_MAX_LENGTH),
                    summary=_child_text(child, "description", max_len=4000),
                    published_at=_child_text(child, "date", "pubdate", max_len=120),
                    author=_child_text(child, "creator", "author", max_len=200),
                    guid=about[:500] if about else None,
                    categories=[],
                )
            )
        return RssToJsonFeed(
            url=url,
            final_url=final_url,
            feed_type="rdf",
            title=title,
            link=link,
            description=description,
            updated_at=updated_at,
            item_count=len(items),
            items=items,
            fetched_at=datetime.now(UTC),
        )

    raise UrlFetchError(422, "URL did not return an RSS, Atom, or RDF feed")


async def fetch_rss_to_json(client: httpx.AsyncClient, url: str, *, limit: int = 20) -> RssToJsonFeed:
    clean = url.strip()
    resource = await fetch_public_resource(
        client,
        clean,
        accept="application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.1",
        max_wire_bytes=RSS_MAX_WIRE_BYTES,
        max_body_bytes=RSS_MAX_BODY_BYTES,
    )
    return parse_feed_xml(resource.body, url=clean, final_url=resource.final_url, limit=limit)


@router.get("/rss-to-json", response_model=RssToJsonFeed, dependencies=[Depends(require_feed_secret)])
async def rss_to_json(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    url: Annotated[str, Query(max_length=URL_MAX_LENGTH)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> RssToJsonFeed:
    clean = url.strip()
    try:
        validate_strict_public_url(clean)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    cache_key = f"kasgate:feed:rss-to-json:v1:{_digest(f'{clean}|{limit}')}"
    cached = await _cache_get(redis, cache_key, RssToJsonFeed)
    if cached is not None:
        return cached
    try:
        feed = await fetch_rss_to_json(client, clean, limit=limit)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    await _cache_set(redis, cache_key, feed, RSS_CACHE_TTL_SECONDS)
    return feed


# ---------------------------------------------------------------- web-metadata endpoint


class RobotsSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    sitemaps: list[str] = []
    disallow_count: int = 0
    allow_count: int = 0


class WebMetadataFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    title: str | None = None
    description: str | None = None
    canonical: str | None = None
    opengraph: dict[str, str] = {}
    twitter: dict[str, str] = {}
    json_ld: list[Any] = []
    robots: RobotsSummary | None = None
    sitemap_urls: list[str] = []
    fetched_at: datetime


class _MetadataHtmlParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []
        self._json_ld_bytes = 0
        self.title: str | None = None
        self.description: str | None = None
        self.canonical: str | None = None
        self.opengraph: dict[str, str] = {}
        self.twitter: dict[str, str] = {}
        self.json_ld: list[Any] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        if tag_l == "title" and self.title is None:
            self._in_title = True
            self._title_parts = []
        elif tag_l == "meta":
            name = (attr_map.get("name") or "").strip().lower()
            prop = (attr_map.get("property") or "").strip().lower()
            content = (attr_map.get("content") or "").strip()
            if not content:
                return
            cleaned = " ".join(content[:2000].split())
            if name == "description" and self.description is None:
                self.description = cleaned
            key = prop or name
            if key.startswith("og:") and len(self.opengraph) < METADATA_MAX_META_KEYS:
                self.opengraph.setdefault(key, cleaned)
            elif key.startswith("twitter:") and len(self.twitter) < METADATA_MAX_META_KEYS:
                self.twitter.setdefault(key, cleaned)
        elif tag_l == "link" and self.canonical is None:
            rels = (attr_map.get("rel") or "").lower().split()
            href = (attr_map.get("href") or "").strip()
            if "canonical" in rels and href:
                with contextlib.suppress(ValueError):
                    candidate = urljoin(self._base_url, href)
                    if urlsplit(candidate).scheme.lower() in {"http", "https"}:
                        self.canonical = candidate[:URL_MAX_LENGTH]
        elif tag_l == "script":
            script_type = (attr_map.get("type") or "").split(";", 1)[0].strip().lower()
            if script_type == "application/ld+json" and len(self.json_ld) < METADATA_MAX_JSON_LD_BLOCKS:
                self._in_json_ld = True
                self._json_ld_parts = []
                self._json_ld_bytes = 0

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "title" and self._in_title:
            self._in_title = False
            joined = " ".join("".join(self._title_parts).split()).strip()
            if joined:
                self.title = joined[:500]
        elif tag_l == "script" and self._in_json_ld:
            self._in_json_ld = False
            raw = "".join(self._json_ld_parts).strip()
            if raw and len(raw.encode("utf-8", errors="replace")) <= METADATA_MAX_JSON_LD_BYTES:
                with contextlib.suppress(json.JSONDecodeError, ValueError):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict | list):
                        self.json_ld.append(parsed)

    def handle_data(self, data: str) -> None:
        if self._in_title and len("".join(self._title_parts)) < 1000:
            self._title_parts.append(data)
        elif self._in_json_ld and self._json_ld_bytes < METADATA_MAX_JSON_LD_BYTES:
            self._json_ld_parts.append(data)
            self._json_ld_bytes += len(data.encode("utf-8", errors="replace"))


def _origin_from_url(url: str) -> str:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").strip("[]").lower()
    bracketed = f"[{host}]" if ":" in host else host
    port = parts.port
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{bracketed}:{port}"
    return f"{scheme}://{bracketed}"


def _parse_robots_txt(url: str, body: bytes) -> RobotsSummary:
    text = body.decode("utf-8", errors="replace")
    sitemaps: list[str] = []
    disallow_count = 0
    allow_count = 0
    for line in text.splitlines()[:5000]:
        cleaned = line.split("#", 1)[0].strip()
        if not cleaned or ":" not in cleaned:
            continue
        directive, value = cleaned.split(":", 1)
        d = directive.strip().lower()
        v = value.strip()
        if d == "sitemap" and v and len(sitemaps) < 20:
            with contextlib.suppress(ValueError):
                if urlsplit(v).scheme.lower() in {"http", "https"}:
                    sitemaps.append(v[:URL_MAX_LENGTH])
        elif d == "disallow" and v:
            disallow_count += 1
        elif d == "allow" and v:
            allow_count += 1
    return RobotsSummary(url=url, sitemaps=sitemaps, disallow_count=disallow_count, allow_count=allow_count)


def _loc_is_http(loc: str) -> bool:
    """True for http(s) sitemap locations; malformed locations (for example http://[invalid/) are skipped."""
    try:
        return urlsplit(loc).scheme.lower() in {"http", "https"}
    except ValueError:
        return False


def _parse_sitemap_xml(body: bytes, max_urls: int) -> tuple[list[str], list[str]]:
    """Parse sitemap XML safely with defusedxml. Returns (page_urls, child_sitemap_urls)."""
    try:
        root = DefusedET.fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise UrlFetchError(422, "sitemap XML contains forbidden DTD or entity declarations") from exc
    except Exception:
        return [], []

    root_tag = _local_tag(str(root.tag))
    page_urls: list[str] = []
    child_sitemaps: list[str] = []

    if root_tag == "urlset":
        for child in root:
            if _local_tag(str(child.tag)) != "url":
                continue
            loc = _child_text(child, "loc", max_len=URL_MAX_LENGTH)
            if loc and _loc_is_http(loc):
                page_urls.append(loc)
                if len(page_urls) >= max_urls:
                    break
    elif root_tag == "sitemapindex":
        for child in root:
            if _local_tag(str(child.tag)) != "sitemap":
                continue
            loc = _child_text(child, "loc", max_len=URL_MAX_LENGTH)
            if loc and _loc_is_http(loc):
                child_sitemaps.append(loc)
                if len(child_sitemaps) >= SITEMAP_MAX_CHILD_FETCHES:
                    break
    return page_urls, child_sitemaps


async def _collect_sitemap_urls(
    client: httpx.AsyncClient,
    origin: str,
    robots: RobotsSummary | None,
    max_urls: int,
) -> list[str]:
    candidates = (
        list(robots.sitemaps[:SITEMAP_MAX_CHILD_FETCHES]) if robots and robots.sitemaps else [f"{origin}/sitemap.xml"]
    )
    collected: list[str] = []
    seen: set[str] = set()
    child_fetches = 0

    for sitemap_url in candidates:
        if len(collected) >= max_urls:
            break
        try:
            res = await fetch_public_resource(
                client,
                sitemap_url,
                accept="application/xml,text/xml;q=0.9,*/*;q=0.1",
                max_wire_bytes=SITEMAP_MAX_WIRE_BYTES,
                max_body_bytes=SITEMAP_MAX_BODY_BYTES,
            )
        except UrlFetchError:
            continue
        page_urls, child_sitemaps = _parse_sitemap_xml(res.body, max_urls - len(collected))
        for u in page_urls:
            if u not in seen:
                seen.add(u)
                collected.append(u)
        for child_url in child_sitemaps:
            if len(collected) >= max_urls or child_fetches >= SITEMAP_MAX_CHILD_FETCHES:
                break
            child_fetches += 1
            try:
                child_res = await fetch_public_resource(
                    client,
                    child_url,
                    accept="application/xml,text/xml;q=0.9,*/*;q=0.1",
                    max_wire_bytes=SITEMAP_MAX_WIRE_BYTES,
                    max_body_bytes=SITEMAP_MAX_BODY_BYTES,
                )
            except UrlFetchError:
                continue
            sub_urls, _ = _parse_sitemap_xml(child_res.body, max_urls - len(collected))
            for u in sub_urls:
                if u not in seen:
                    seen.add(u)
                    collected.append(u)
                    if len(collected) >= max_urls:
                        break
    return collected[:max_urls]


async def fetch_web_metadata(
    client: httpx.AsyncClient,
    url: str,
    *,
    include_sitemap: bool = True,
    max_sitemap_urls: int = 50,
) -> WebMetadataFeed:
    clean = url.strip()
    resource = await fetch_public_resource(
        client,
        clean,
        accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        max_wire_bytes=METADATA_MAX_WIRE_BYTES,
        max_body_bytes=METADATA_MAX_BODY_BYTES,
    )
    parser = _MetadataHtmlParser(resource.final_url)
    parser.feed(resource.body.decode("utf-8", errors="replace"))
    parser.close()

    robots: RobotsSummary | None = None
    sitemap_urls: list[str] = []
    if include_sitemap:
        origin = _origin_from_url(resource.final_url)
        robots_url = f"{origin}/robots.txt"
        try:
            robots_res = await fetch_public_resource(
                client,
                robots_url,
                accept="text/plain,*/*;q=0.1",
                max_wire_bytes=ROBOTS_MAX_BYTES,
                max_body_bytes=ROBOTS_MAX_BYTES,
            )
            robots = _parse_robots_txt(robots_res.final_url, robots_res.body)
        except UrlFetchError:
            robots = None
        sitemap_urls = await _collect_sitemap_urls(client, origin, robots, max_sitemap_urls)

    return WebMetadataFeed(
        url=clean,
        final_url=resource.final_url,
        title=parser.title,
        description=parser.description,
        canonical=parser.canonical,
        opengraph=parser.opengraph,
        twitter=parser.twitter,
        json_ld=parser.json_ld,
        robots=robots,
        sitemap_urls=sitemap_urls,
        fetched_at=datetime.now(UTC),
    )


@router.get("/web-metadata", response_model=WebMetadataFeed, dependencies=[Depends(require_feed_secret)])
async def web_metadata(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    url: Annotated[str, Query(max_length=URL_MAX_LENGTH)],
    include_sitemap: Annotated[bool, Query()] = True,
    max_sitemap_urls: Annotated[int, Query(ge=1, le=200)] = 50,
) -> WebMetadataFeed:
    clean = url.strip()
    try:
        validate_strict_public_url(clean)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    cache_key = f"kasgate:feed:web-metadata:v1:{_digest(f'{clean}|{include_sitemap}|{max_sitemap_urls}')}"
    cached = await _cache_get(redis, cache_key, WebMetadataFeed)
    if cached is not None:
        return cached
    try:
        feed = await fetch_web_metadata(
            client,
            clean,
            include_sitemap=include_sitemap,
            max_sitemap_urls=max_sitemap_urls,
        )
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    await _cache_set(redis, cache_key, feed, METADATA_CACHE_TTL_SECONDS)
    return feed
