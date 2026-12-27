"""Guarded outbound fetch and deterministic store reconnaissance for guided store setup.

Every request goes through the gateway's DNS pinned `GuardedTransport` (the socket is opened to an address that was
checked to be public), is HTTPS only, follows at most two redirects and re-validates every hop, asks for
`Accept-Encoding: identity`, refuses any compressed response before reading it, reads raw wire bytes, and stops at a
strict byte cap (256 KiB for HTML, 64 KiB for JSON) within an 8 second budget.

Reconnaissance is a pure static parse of the HTML with an allowlist of eight facts. Raw HTML is never stored, logged,
returned, or passed anywhere else.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import Any, Final, Literal
from urllib.parse import urljoin, urlsplit

import httpx

from app.security import GuardedTransport, UpstreamBlockedError, resolve_public_address

HTML_MAX_BYTES: Final = 256 * 1024
JSON_MAX_BYTES: Final = 64 * 1024
FETCH_TIMEOUT_SECONDS: Final = 8.0
MAX_REDIRECTS: Final = 2
STORE_URL_MAX_LENGTH: Final = 500
USER_AGENT: Final = "KasGate-StoreSetup/1.0"

FetchKind = Literal["html", "json"]


class StoreUrlError(ValueError):
    """The store URL is not an acceptable public HTTPS URL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class StoreFetchError(Exception):
    """A guarded fetch failed. `code` is a stable, secret-free error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    status_code: int
    content_type: str
    body: bytes


def normalize_store_url(value: str) -> str:
    """Validate the syntax of a store URL: HTTPS, no credentials, default port only, public host name shape."""
    raw = value.strip()
    if not raw or len(raw) > STORE_URL_MAX_LENGTH:
        raise StoreUrlError("invalid_store_url", "store_url must be a non empty https URL of at most 500 characters")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in raw):
        raise StoreUrlError("invalid_store_url", "store_url must be printable ASCII without spaces")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise StoreUrlError("invalid_store_url", "store_url is malformed") from exc
    if parts.scheme.lower() != "https":
        raise StoreUrlError("https_required", "store_url must start with https://")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise StoreUrlError("invalid_store_url", "store_url must not contain credentials")
    host = (parts.hostname or "").strip(".").lower()
    if not host:
        raise StoreUrlError("invalid_store_url", "store_url must include a host name")
    if port is not None and port != 443:
        raise StoreUrlError("invalid_store_url", "store_url must use the default https port 443")
    if parts.fragment:
        raise StoreUrlError("invalid_store_url", "store_url must not contain a fragment")
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is None:
        if "." not in host or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa")):
            raise StoreUrlError("store_url_blocked", "store_url must be a public host name")
        if not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host:
            raise StoreUrlError("invalid_store_url", "store_url host name is malformed")
    path = parts.path or "/"
    query = f"?{parts.query}" if parts.query else ""
    host_out = f"[{host}]" if literal is not None and literal.version == 6 else host
    normalized = f"https://{host_out}{path}{query}"
    if len(normalized) > STORE_URL_MAX_LENGTH:
        raise StoreUrlError("invalid_store_url", "store_url is too long")
    return normalized


async def validate_public_https_url(url: str) -> str:
    """Syntax check plus a DNS resolution where every resolved address must be public."""
    normalized = normalize_store_url(url)
    host = urlsplit(normalized).hostname or ""
    try:
        await resolve_public_address(host, 443)
    except UpstreamBlockedError as exc:
        raise StoreUrlError("store_url_blocked", "store_url does not resolve to a public address") from exc
    return normalized


def build_onboarding_client() -> httpx.AsyncClient:
    """Client factory (replaced in tests). DNS pinned guard, no automatic redirects, no environment proxies."""
    return httpx.AsyncClient(
        transport=GuardedTransport(limits=httpx.Limits(max_connections=10, max_keepalive_connections=2)),
        timeout=httpx.Timeout(FETCH_TIMEOUT_SECONDS, connect=5.0),
        follow_redirects=False,
        trust_env=False,
    )


async def _read_capped(response: httpx.Response, cap: int) -> bytes:
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in {"", "identity"}:
        raise StoreFetchError("compressed_response", "the store returned a compressed response")
    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > cap:
        raise StoreFetchError("response_too_large", "the store response exceeds the size limit")
    total = 0
    chunks: list[bytes] = []
    if response.is_stream_consumed:  # pragma: no cover - only for already buffered test transports
        raw = response.content
        if len(raw) > cap:
            raise StoreFetchError("response_too_large", "the store response exceeds the size limit")
        return raw
    async for chunk in response.aiter_raw():
        total += len(chunk)
        if total > cap:
            raise StoreFetchError("response_too_large", "the store response exceeds the size limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def _fetch(
    method: str,
    url: str,
    *,
    kind: FetchKind,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
    follow_redirects: bool = True,
) -> FetchResult:
    cap = HTML_MAX_BYTES if kind == "html" else JSON_MAX_BYTES
    accept = "text/html,application/xhtml+xml" if kind == "html" else "application/json"
    base_headers = {"Accept": accept, "Accept-Encoding": "identity", "User-Agent": USER_AGENT}
    if headers:
        base_headers.update(headers)
    current = url
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            async with build_onboarding_client() as client:
                for hop in range(MAX_REDIRECTS + 1):
                    try:
                        current = await validate_public_https_url(current)
                    except StoreUrlError as exc:
                        code = "redirect_blocked" if hop else exc.code
                        raise StoreFetchError(code, exc.message) from exc
                    request = client.build_request(
                        method if hop == 0 else "GET",
                        current,
                        headers=base_headers,
                        content=content if hop == 0 else None,
                    )
                    response = await client.send(request, stream=True, follow_redirects=False)
                    try:
                        if follow_redirects and response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise StoreFetchError("bad_redirect", "the store sent a redirect without a location")
                            if hop >= MAX_REDIRECTS:
                                raise StoreFetchError("too_many_redirects", "the store redirected too many times")
                            current = urljoin(current, location)
                            continue
                        body = await _read_capped(response, cap)
                        return FetchResult(
                            url=current,
                            status_code=response.status_code,
                            content_type=response.headers.get("content-type", ""),
                            body=body,
                        )
                    finally:
                        await response.aclose()
    except TimeoutError as exc:
        raise StoreFetchError("store_timeout", "the store did not answer in time") from exc
    except httpx.HTTPError as exc:
        raise StoreFetchError("store_unreachable", "the store could not be reached securely") from exc
    raise StoreFetchError("too_many_redirects", "the store redirected too many times")


async def fetch_store_html(url: str) -> FetchResult:
    return await _fetch("GET", url, kind="html")


async def fetch_store_json(url: str, headers: dict[str, str] | None = None) -> FetchResult:
    return await _fetch("GET", url, kind="json", headers=headers, follow_redirects=False)


async def post_store_json(url: str, body: bytes, headers: dict[str, str]) -> FetchResult:
    """POST JSON to the store plugin. Redirects are never followed for signed requests."""
    merged = {"Content-Type": "application/json", **headers}
    return await _fetch("POST", url, kind="json", headers=merged, content=body, follow_redirects=False)


def parse_json_object(body: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- deterministic allowlist parser

_VERSION_RE: Final = re.compile(r"^[0-9][0-9A-Za-z.\-]{0,19}$")
_CURRENCY_RE: Final = re.compile(r"^[A-Z]{3}$")
_WC_VER_RE: Final = re.compile(r"/plugins/woocommerce/[^\"'\s>]*[?&]ver=([0-9][0-9A-Za-z.\-]{0,19})")
_WP_VER_RE: Final = re.compile(r"/wp-includes/[^\"'\s>]*[?&]ver=([0-9][0-9A-Za-z.\-]{0,19})")
_PLUGIN_MARKERS: Final = ("kasgate-pay-for-woocommerce", "woocommerce-kasgate-pay", "kasgate-checkout-badge")


@dataclass(slots=True)
class ReconFacts:
    platform: str | None = None
    store_name: str | None = None
    currency: str | None = None
    https_ok: bool = False
    plugin_detected: bool = False
    wc_version: str | None = None
    wp_version: str | None = None
    hpos_enabled: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_text(value: str, limit: int = 120) -> str | None:
    cleaned = "".join(ch for ch in value if ch.isprintable()).strip()
    return cleaned[:limit] or None


class _ReconParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.generator: list[str] = []
        self.og_site_name: str | None = None
        self.title_parts: list[str] = []
        self.in_title = False
        self.currency: str | None = None
        self.verification: list[str] = []
        self.body_classes: list[str] = []
        self.shopify = False
        self.woocommerce = False
        self.plugin = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            name = a.get("name", "").lower()
            prop = a.get("property", "").lower()
            content = a.get("content", "")
            if name == "generator":
                self.generator.append(content)
            elif prop == "og:site_name" and self.og_site_name is None:
                self.og_site_name = content
            elif name == "kasgate-site-verification":
                self.verification.append(content.strip())
            if prop in {"product:price:currency", "og:price:currency"} and self.currency is None:
                self.currency = content.strip().upper()
        elif tag == "title":
            self.in_title = True
        elif tag == "body":
            self.body_classes.append(a.get("class", ""))
        src = a.get("href", "") + " " + a.get("src", "")
        lowered = src.lower()
        if "cdn.shopify.com" in lowered or "/cdn/shop/" in lowered:
            self.shopify = True
        if "/wp-content/plugins/woocommerce/" in lowered:
            self.woocommerce = True
        if any(marker in lowered for marker in _PLUGIN_MARKERS):
            self.plugin = True
        if "ver=" in lowered:
            m = _WC_VER_RE.search(src)
            if m and not hasattr(self, "wc_version"):
                self.wc_version = m.group(1)
            m = _WP_VER_RE.search(src)
            if m and not hasattr(self, "wp_version"):
                self.wp_version = m.group(1)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title and len(self.title_parts) < 20:
            self.title_parts.append(data)
        if "Shopify.shop" in data or "shopify-features" in data:
            self.shopify = True
        if "woocommerce-currency" in data.lower():
            self.woocommerce = True


def _parse(html: str) -> _ReconParser:
    parser = _ReconParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001, S110 - malformed markup yields whatever was parsed so far
        return parser
    return parser


def parse_recon(html_bytes: bytes, *, final_url: str, expected_platform: str) -> ReconFacts:
    """Extract ONLY the allowlisted facts from static HTML."""
    html = html_bytes.decode("utf-8", errors="replace")
    p = _parse(html)
    facts = ReconFacts()
    generators = " ".join(p.generator).lower()
    classes = " ".join(p.body_classes).lower()
    if "woocommerce" in generators or p.woocommerce or "woocommerce" in classes:
        facts.platform = "woocommerce"
    elif "shopify" in generators or p.shopify:
        facts.platform = "shopify"
    else:
        facts.platform = None
    name = p.og_site_name
    if not name and p.title_parts:
        title = " ".join("".join(p.title_parts).split())
        name = re.split(r"\s+[|–—\-]\s+", title)[0]
    facts.store_name = _clean_text(name) if name else None
    if p.currency and _CURRENCY_RE.fullmatch(p.currency):
        facts.currency = p.currency
    facts.https_ok = urlsplit(final_url).scheme == "https"
    facts.plugin_detected = p.plugin or "kasgate" in classes and expected_platform == "woocommerce"
    wc_version = getattr(p, "wc_version", None)
    wp_version = getattr(p, "wp_version", None)
    for gen in p.generator:
        m = re.search(r"WooCommerce\s+([0-9][0-9A-Za-z.\-]{0,19})", gen)
        if m and wc_version is None:
            wc_version = m.group(1)
        m = re.search(r"WordPress\s+([0-9][0-9A-Za-z.\-]{0,19})", gen)
        if m and wp_version is None:
            wp_version = m.group(1)
    facts.wc_version = wc_version if wc_version and _VERSION_RE.fullmatch(wc_version) else None
    facts.wp_version = wp_version if wp_version and _VERSION_RE.fullmatch(wp_version) else None
    if facts.platform == "woocommerce":
        # HPOS cannot be observed from public HTML; it stays unknown until the plugin reports it during pairing.
        facts.hpos_enabled = None
    return facts


def extract_verification_tokens(html_bytes: bytes) -> list[str]:
    p = _parse(html_bytes.decode("utf-8", errors="replace"))
    return [token for token in p.verification if token]
