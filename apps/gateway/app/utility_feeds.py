"""Five public utility feeds served under GET /internal/feeds/* (secret-gated like the other feeds).

* /url-to-markdown - fetch a public web page through the SSRF guard and convert it to Markdown.
* /crypto-prices - spot USD prices and 24h change (CoinGecko, Binance as the fallback).
* /kaspa-tx - a Kaspa transaction summary from the public REST API of the configured network.
* /dns-whois - DNS records over HTTPS (Cloudflare, Google as the fallback) plus RDAP registration data.
* /weather - current conditions and a 7-day forecast from Open-Meteo.

Every route requires the shared X-KasGate-Feed-Secret header and answers 404 without it.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
from datetime import UTC, datetime
from decimal import Decimal
from html.parser import HTMLParser
from typing import Annotated, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_serializer
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import SOMPI_PER_KAS, get_settings
from app.deps import get_http_client, get_redis
from app.feeds import PUBLIC_API_BY_NETWORK, require_feed_secret
from app.schemas import _BLOCKED_UPSTREAM_SUFFIXES, is_forbidden_ip
from app.security import UpstreamBlockedError, resolve_public_address

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

UTILITY_FETCH_TIMEOUT_SECONDS = 8.0
USER_AGENT = "KasGate-UtilityFeed/1.0"

# url-to-markdown
URL_MAX_LENGTH = 2048
URL_MAX_REDIRECTS = 3
URL_MAX_BODY_BYTES = 2 * 1024 * 1024
MARKDOWN_MAX_BYTES = 50 * 1024
MARKDOWN_BUFFER_MARGIN_BYTES = 4 * 1024
MAX_NESTING_DEPTH = 16
RDAP_MAX_BODY_BYTES = 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")
_DEFAULT_PORTS = {"http": 80, "https": 443}

# crypto-prices
CRYPTO_CACHE_TTL_SECONDS = 30
CRYPTO_DEFAULT_SYMBOLS: tuple[str, ...] = ("KAS", "BTC", "ETH", "SOL", "USDC", "USDT")
CRYPTO_MAX_SYMBOLS = 20
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,10}$")
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
BINANCE_URL = "https://api.binance.com/api/v3/ticker/24hr"
COINGECKO_IDS: dict[str, str] = {
    "KAS": "kaspa",
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "USDC": "usd-coin",
    "USDT": "tether",
    "BNB": "binancecoin",
    "XRP": "ripple",
    "ADA": "cardano",
    "DOGE": "dogecoin",
    "AVAX": "avalanche-2",
    "TRX": "tron",
    "TON": "the-open-network",
    "LINK": "chainlink",
    "DOT": "polkadot",
    "MATIC": "matic-network",
    "POL": "polygon-ecosystem-token",
    "LTC": "litecoin",
    "BCH": "bitcoin-cash",
    "SUI": "sui",
    "ARB": "arbitrum",
    "OP": "optimism",
    "ATOM": "cosmos",
    "NEAR": "near",
    "UNI": "uniswap",
    "AAVE": "aave",
    "SHIB": "shiba-inu",
    "PEPE": "pepe",
    "DAI": "dai",
    "XLM": "stellar",
    "ETC": "ethereum-classic",
    "FIL": "filecoin",
    "HBAR": "hedera-hashgraph",
    "ICP": "internet-computer",
    "APT": "aptos",
    "ALGO": "algorand",
    "VET": "vechain",
    "MKR": "maker",
    "LDO": "lido-dao",
    "CRO": "crypto-com-chain",
    "GRT": "the-graph",
}

# kaspa-tx
KASPA_TX_ACCEPTED_TTL_SECONDS = 15
KASPA_TX_UNACCEPTED_TTL_SECONDS = 5
_TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# dns-whois
DNS_CACHE_TTL_SECONDS = 60
DOH_CLOUDFLARE_URL = "https://cloudflare-dns.com/dns-query"
DOH_GOOGLE_URL = "https://dns.google/resolve"
RDAP_URL = "https://rdap.org/domain/"
RDAP_MAX_REDIRECTS = 3
DNS_RECORD_TYPES: tuple[str, ...] = ("A", "AAAA", "MX", "TXT", "NS")
_DNS_TYPE_CODES = {1: "A", 28: "AAAA", 15: "MX", 16: "TXT", 2: "NS"}
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# weather
WEATHER_CACHE_TTL_SECONDS = 300
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
WMO_DESCRIPTIONS: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow fall",
    73: "Moderate snow fall",
    75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
NonNegativeInt = Annotated[int, Field(ge=0)]
KasAmount = Annotated[Decimal, Field(ge=0, max_digits=28, decimal_places=8, allow_inf_nan=False)]

BACKTICK = chr(96)
FENCE = BACKTICK * 3
_FENCE_MARK = "\x00fence\x00"
_CODE_MARK = "\x00code\x00"


def _error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


# ---------------------------------------------------------------- cache helpers


async def _cache_get[T: BaseModel](redis: Redis, key: str, model: type[T]) -> T | None:
    try:
        cached = await redis.get(key)
    except RedisError:
        logger.warning("%s cache read failed", key, exc_info=True)
        return None
    if isinstance(cached, str | bytes) and cached:
        try:
            return model.model_validate_json(cached)
        except ValidationError:
            logger.warning("%s cache held an invalid entry", key, exc_info=True)
    return None


async def _cache_set(redis: Redis, key: str, value: BaseModel, ttl_seconds: int) -> None:
    try:
        await redis.set(key, value.model_dump_json(), ex=ttl_seconds)
    except RedisError:
        logger.warning("%s cache write failed", key, exc_info=True)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------- url-to-markdown: SSRF-safe fetch


class UrlFetchError(Exception):
    """A URL could not be fetched; carries the HTTP status to answer with."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def validate_public_url(url: str) -> tuple[str, int]:
    """Static checks: http(s), a host, no credentials, no local names, no non-public IP literal.

    Returns (host, port).
    """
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
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if is_forbidden_ip(ip):
            raise UrlFetchError(422, "url may not target a private or reserved IP")
    return host, port if port is not None else _DEFAULT_PORTS[scheme]


async def ensure_public_target(url: str) -> None:
    """Static checks plus request-time DNS resolution: every resolved address must be public."""
    host, port = validate_public_url(url)
    try:
        await resolve_public_address(host, port)
    except UpstreamBlockedError as exc:
        raise UrlFetchError(422, "url must resolve to a public address") from exc


class FetchedPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    final_url: str
    body: bytes
    charset: str | None


def _charset(content_type: str) -> str | None:
    match = re.search(r"charset\s*=\s*\"?([\w.:-]+)", content_type, re.IGNORECASE)
    return match.group(1) if match else None


def _is_identity_encoded(response: httpx.Response) -> bool:
    encoding = response.headers.get("content-encoding", "").strip().lower()
    return encoding in {"", "identity"}


async def _read_bounded(response: httpx.Response) -> bytes:
    """Read the body (callers refuse non-identity encodings first), stopping past the 2 MiB limit."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > URL_MAX_BODY_BYTES:
            raise UrlFetchError(422, "page exceeds the 2 MiB size limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_public_page(client: httpx.AsyncClient, url: str) -> FetchedPage:
    """Fetch a page, following at most 3 redirects by hand and re-validating every hop against the SSRF rules."""
    current = url.strip()
    hop = 0
    try:
        async with asyncio.timeout(UTILITY_FETCH_TIMEOUT_SECONDS):
            for hop in range(URL_MAX_REDIRECTS + 1):
                await ensure_public_target(current)
                request = client.build_request(
                    "GET",
                    current,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                        # Ask for an unencoded body so the byte cap below counts the bytes actually received.
                        "Accept-Encoding": "identity",
                    },
                    timeout=httpx.Timeout(UTILITY_FETCH_TIMEOUT_SECONDS),
                )
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.status_code in _REDIRECT_STATUSES and response.headers.get("location"):
                        if hop == URL_MAX_REDIRECTS:
                            raise UrlFetchError(422, f"url redirected more than {URL_MAX_REDIRECTS} times")
                        try:
                            current = urljoin(current, response.headers["location"])
                        except ValueError as exc:
                            raise UrlFetchError(502, "page redirected to an invalid location") from exc
                        continue
                    if response.status_code >= 400:
                        raise UrlFetchError(502, f"page answered with HTTP {response.status_code}")
                    if 300 <= response.status_code < 400:
                        raise UrlFetchError(502, "page answered with a redirect without a location")
                    if not _is_identity_encoded(response):
                        raise UrlFetchError(502, "page answered with an unsupported content encoding")
                    content_type = response.headers.get("content-type", "")
                    if content_type and not content_type.lower().startswith(_HTML_CONTENT_TYPES):
                        raise UrlFetchError(422, "url did not return an HTML page")
                    declared = response.headers.get("content-length")
                    if declared is not None and declared.isdigit() and int(declared) > URL_MAX_BODY_BYTES:
                        raise UrlFetchError(422, "page exceeds the 2 MiB size limit")
                    body = await _read_bounded(response)
                    return FetchedPage(final_url=current, body=body, charset=_charset(content_type))
                finally:
                    await response.aclose()
    except UrlFetchError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise UrlFetchError(504, "page did not answer in time") from exc
    except httpx.InvalidURL as exc:
        raise UrlFetchError(422 if hop == 0 else 502, "url is not a valid URL") from exc
    except ValueError as exc:
        raise UrlFetchError(422 if hop == 0 else 502, "url is not a valid URL") from exc
    except (httpx.HTTPError, OSError) as exc:
        # A connection refused by the SSRF-guarded transport (for example DNS rebinding) lands here too.
        raise UrlFetchError(502, "page could not be fetched") from exc
    raise UrlFetchError(422, f"url redirected more than {URL_MAX_REDIRECTS} times")


# ---------------------------------------------------------------- url-to-markdown: HTML conversion

_SKIP_TAGS = frozenset(
    {"script", "style", "noscript", "svg", "nav", "footer", "template", "iframe", "object", "canvas"}
)
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "main", "aside", "header", "table", "tr", "dl", "dt", "dd", "figure"}
)
_HEADINGS = {f"h{level}": level for level in range(1, 7)}
_VOID_TAGS = frozenset({"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base", "col", "embed"})


class _HtmlToMarkdown(HTMLParser):
    """Small streaming HTML-to-Markdown converter (headings, links, lists, paragraphs, quotes, code).

    Every callback is O(1) apart from the emitted text itself: trailing-character state replaces joining the output,
    list and blockquote nesting is capped at MAX_NESTING_DEPTH, and output stops being buffered once it exceeds
    MARKDOWN_MAX_BYTES plus a small margin (``truncated`` is then True).
    """

    def __init__(self, base_url: str, buffer_limit: int = MARKDOWN_MAX_BYTES + MARKDOWN_BUFFER_MARGIN_BYTES) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title: str | None = None
        self.description: str | None = None
        self.canonical: str | None = None
        self.truncated = False
        self._buffer_limit = buffer_limit
        self._bytes = 0
        self._out: list[str] = []
        self._tail = ""  # last two characters written to _out
        self._has_content = False  # whether _out holds any non-whitespace character
        self._skip: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._pre_depth = 0
        self._quote_depth = 0
        self._quote_ignored = 0
        self._lists: list[list[int]] = []  # [ordered (1/0), counter]
        self._lists_ignored = 0
        self._links: list[tuple[str | None, list[str]]] = []
        self._links_ignored = 0

    # -- O(1) state helpers

    def _ends_with(self, suffix: str) -> bool:
        return self._tail.endswith(suffix)

    def _ends_line(self) -> bool:
        """True when nothing was written yet or the last character is a newline."""
        return not self._tail or self._tail.endswith("\n")

    def _write(self, text: str) -> None:
        if not text or self.truncated:
            return
        size = len(text.encode("utf-8", errors="replace"))
        if self._bytes + size > self._buffer_limit:
            room = self._buffer_limit - self._bytes
            text = text.encode("utf-8", errors="replace")[: max(room, 0)].decode("utf-8", errors="ignore")
            self.truncated = True
            size = len(text.encode("utf-8"))
            if not text:
                return
        self._out.append(text)
        self._bytes += size
        self._tail = (self._tail + text)[-2:]
        if not self._has_content and text.strip("\x00 \t\r\n"):
            self._has_content = True

    def _emit(self, text: str) -> None:
        if self._links:
            if not self.truncated:
                self._links[-1][1].append(text)
        else:
            self._write(text)

    def _block(self) -> None:
        if self._links:
            return
        if not self._has_content or self._ends_with("\n\n"):
            return
        self._write("\n" if self._ends_with("\n") else "\n\n")

    # -- metadata

    def _meta(self, attrs: dict[str, str | None]) -> None:
        name = (attrs.get("name") or attrs.get("property") or "").lower()
        content = attrs.get("content")
        if content and self.description is None and name in {"description", "og:description"}:
            self.description = " ".join(content[:2000].split()) or None

    def _link_tag(self, attrs: dict[str, str | None]) -> None:
        rels = (attrs.get("rel") or "").lower().split()
        href = attrs.get("href")
        if "canonical" not in rels or not href or self.canonical is not None:
            return
        try:
            candidate = urljoin(self.base_url, href.strip())
            scheme = urlsplit(candidate).scheme.lower()
        except ValueError:
            return
        if scheme in {"http", "https"}:
            self.canonical = candidate

    def _link_target(self, href: str) -> str | None:
        if not href:
            return None
        try:
            target = urljoin(self.base_url, href)
            scheme = urlsplit(target).scheme.lower()
        except ValueError:
            return None
        return target if scheme in {"http", "https", "mailto"} else None

    # -- parser callbacks

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = dict(attrs_list)
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            self._meta(attrs)
            return
        if tag == "link":
            self._link_tag(attrs)
            return
        if tag in _SKIP_TAGS:
            self._skip.append(tag)
            return
        if self._skip or self.truncated:
            return
        if tag == "pre":
            self._block()
            self._emit(_FENCE_MARK)
            self._pre_depth += 1
            return
        if self._pre_depth:
            return
        if tag in _HEADINGS:
            self._block()
            self._emit("#" * _HEADINGS[tag] + " ")
        elif tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._block()
            self._emit("---")
            self._block()
        elif tag in {"ul", "ol"}:
            if len(self._lists) >= MAX_NESTING_DEPTH:
                self._lists_ignored += 1
                return
            if self._lists:
                if not self._ends_line():
                    self._emit("\n")
            else:
                self._block()
            self._lists.append([1 if tag == "ol" else 0, 0])
        elif tag == "li":
            if self._tail and not self._ends_with("\n"):
                self._emit("\n")
            indent = "  " * max(len(self._lists) - 1, 0)
            if self._lists and self._lists[-1][0]:
                self._lists[-1][1] += 1
                self._emit(f"{indent}{self._lists[-1][1]}. ")
            else:
                self._emit(f"{indent}- ")
        elif tag == "blockquote":
            if self._quote_depth >= MAX_NESTING_DEPTH:
                self._quote_ignored += 1
                return
            self._block()
            self._quote_depth += 1
        elif tag == "a":
            if self._links:  # nested anchors: flatten into the open link
                self._links_ignored += 1
                return
            self._links.append((self._link_target((attrs.get("href") or "").strip()), []))
        elif tag == "code":
            self._emit(_CODE_MARK)
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag in _BLOCK_TAGS:
            self._block()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self._in_title = False
            if self.title is None:
                self.title = " ".join("".join(self._title_parts).split())[:500] or None
            return
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
            return
        if self.truncated and not self._links:
            return
        if tag == "pre":
            if self._pre_depth:
                self._pre_depth -= 1
                if not self._ends_line():
                    self._emit("\n")
                self._emit(_FENCE_MARK)
                self._block()
            return
        if self._pre_depth:
            return
        if tag in _HEADINGS or tag in _BLOCK_TAGS:
            self._block()
        elif tag in {"ul", "ol"}:
            if self._lists_ignored:
                self._lists_ignored -= 1
                return
            if self._lists:
                self._lists.pop()
            if not self._lists:
                self._block()
        elif tag == "li":
            if self._tail and not self._ends_with("\n"):
                self._emit("\n")
        elif tag == "blockquote":
            if self._quote_ignored:
                self._quote_ignored -= 1
                return
            self._quote_depth = max(self._quote_depth - 1, 0)
            self._block()
        elif tag == "a" and self._links_ignored:
            self._links_ignored -= 1
        elif tag == "a" and self._links:
            target, parts = self._links.pop()
            text = " ".join("".join(parts).split())
            if target and text:
                self._write(f"[{text}]({target})")
            elif target:
                self._write(target)
            else:
                self._write(text)
        elif tag == "code":
            self._emit(_CODE_MARK)
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            if sum(len(part) for part in self._title_parts) < 2000:
                self._title_parts.append(data[:2000])
            return
        if self._skip or self.truncated:
            return
        if self._pre_depth:
            self._emit(data.replace("\x00", ""))
            return
        text = re.sub(r"\s+", " ", data.replace("\x00", ""))
        if not text:
            return
        if text == " " and (self._ends_line() or self._ends_with(" ")):
            return
        if self._quote_depth and not self._links and self._ends_line():
            self._emit("> " * self._quote_depth)
        self._emit(text)

    def markdown(self) -> str:
        while self._links:
            _, parts = self._links.pop()
            self._write("".join(parts))
        raw = "".join(self._out)
        pieces = raw.split(_FENCE_MARK)
        rendered: list[str] = []
        for index, piece in enumerate(pieces):
            if index % 2 == 1 and index < len(pieces) - (0 if len(pieces) % 2 == 0 else 1):
                body = piece.strip("\n").replace(_CODE_MARK, "")
                rendered.append("\n\n" + FENCE + "\n" + body + "\n" + FENCE + "\n\n")
            else:
                rendered.append(piece.replace(_CODE_MARK, "\x02"))
        text = "".join(rendered)
        if text.count("\x02") % 2:
            head, _, tail = text.rpartition("\x02")
            text = head + tail
        text = text.replace("\x02", BACKTICK)
        lines: list[str] = []
        fence_open = False
        for line in text.split("\n"):
            if line.strip() == FENCE:
                fence_open = not fence_open
                lines.append(FENCE)
                continue
            if fence_open:
                lines.append(line)
            else:
                lines.append(line.rstrip() if line.startswith((" ", ">")) else line.strip())
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        return text + "\n" if text else ""


def html_to_markdown(html: str, base_url: str) -> tuple[str, str | None, str | None, str | None, bool]:
    """Return (markdown, title, description, canonical, truncated) for an HTML document."""
    parser = _HtmlToMarkdown(base_url)
    parser.feed(html)
    parser.close()
    return parser.markdown(), parser.title, parser.description, parser.canonical, parser.truncated


def cap_markdown(markdown: str, limit: int = MARKDOWN_MAX_BYTES) -> tuple[str, bool]:
    encoded = markdown.encode("utf-8")
    if len(encoded) <= limit:
        return markdown, False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


def decode_html(body: bytes, charset: str | None) -> str:
    for encoding in (charset, "utf-8"):
        if not encoding:
            continue
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


class UrlToMarkdownFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    title: str | None
    description: str | None
    canonical: str | None
    markdown: str
    truncated: bool
    fetched_at: datetime


@router.get("/url-to-markdown", response_model=UrlToMarkdownFeed, dependencies=[Depends(require_feed_secret)])
async def url_to_markdown(
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    url: Annotated[str, Query(min_length=1, max_length=URL_MAX_LENGTH)],
) -> UrlToMarkdownFeed:
    try:
        page = await fetch_public_page(client, url)
    except UrlFetchError as exc:
        raise _error(exc.status_code, exc.detail) from exc
    markdown, title, description, canonical, buffer_truncated = html_to_markdown(
        decode_html(page.body, page.charset), page.final_url
    )
    markdown, truncated = cap_markdown(markdown)
    truncated = truncated or buffer_truncated
    return UrlToMarkdownFeed(
        url=url,
        final_url=page.final_url,
        title=title,
        description=description,
        canonical=canonical,
        markdown=markdown,
        truncated=truncated,
        fetched_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------- crypto-prices


class CryptoPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    usd: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    usd_24h_change: FiniteFloat | None
    source: Literal["coingecko", "binance"]


class CryptoPricesFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prices: list[CryptoPrice]
    unavailable: list[str]
    fetched_at: datetime


def parse_symbols(raw: str | None) -> list[str]:
    """Normalize the symbols query: uppercase, trimmed, de-duplicated in order; the default basket when empty."""
    if raw is None or not raw.strip():
        return list(CRYPTO_DEFAULT_SYMBOLS)
    symbols: list[str] = []
    for part in raw.split(","):
        symbol = part.strip().upper()
        if not symbol:
            continue
        if not _SYMBOL_RE.fullmatch(symbol):
            raise _error(422, "each symbol must be 2-10 letters or digits")
        if symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        return list(CRYPTO_DEFAULT_SYMBOLS)
    if len(symbols) > CRYPTO_MAX_SYMBOLS:
        raise _error(422, f"at most {CRYPTO_MAX_SYMBOLS} symbols are allowed")
    return symbols


class _CgQuote(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usd: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    usd_24h_change: FiniteFloat | None = None


class _BnQuote(BaseModel):
    model_config = ConfigDict(extra="ignore")

    lastPrice: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    priceChangePercent: FiniteFloat | None = None


async def _coingecko_prices(client: httpx.AsyncClient, symbols: list[str]) -> dict[str, CryptoPrice]:
    mapped = {symbol: COINGECKO_IDS[symbol] for symbol in symbols if symbol in COINGECKO_IDS}
    if not mapped:
        return {}
    response = await client.get(
        COINGECKO_URL,
        params={"ids": ",".join(mapped.values()), "vs_currencies": "usd", "include_24hr_change": "true"},
        timeout=UTILITY_FETCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("unexpected CoinGecko reply")
    found: dict[str, CryptoPrice] = {}
    for symbol, coin_id in mapped.items():
        entry = payload.get(coin_id)
        if entry is None:
            continue
        try:
            quote = _CgQuote.model_validate(entry)
        except ValidationError:
            continue
        found[symbol] = CryptoPrice(
            symbol=symbol, usd=quote.usd, usd_24h_change=quote.usd_24h_change, source="coingecko"
        )
    return found


async def _binance_price(client: httpx.AsyncClient, symbol: str) -> CryptoPrice | None:
    if symbol == "USDT":
        return None
    response = await client.get(BINANCE_URL, params={"symbol": f"{symbol}USDT"}, timeout=UTILITY_FETCH_TIMEOUT_SECONDS)
    if response.status_code != 200:
        return None
    try:
        quote = _BnQuote.model_validate_json(response.content)
    except ValidationError:
        return None
    return CryptoPrice(symbol=symbol, usd=quote.lastPrice, usd_24h_change=quote.priceChangePercent, source="binance")


async def fetch_crypto_prices(client: httpx.AsyncClient, symbols: list[str]) -> CryptoPricesFeed:
    found: dict[str, CryptoPrice] = {}
    try:
        found = await _coingecko_prices(client, symbols)
    except (httpx.HTTPError, ValueError):
        logger.warning("crypto prices: CoinGecko failed", exc_info=True)
    missing = [symbol for symbol in symbols if symbol not in found]
    if missing:
        results = await asyncio.gather(*(_binance_price(client, symbol) for symbol in missing), return_exceptions=True)
        for symbol, result in zip(missing, results, strict=True):
            if isinstance(result, CryptoPrice):
                found[symbol] = result
    if not found:
        raise LookupError("no crypto price source is available")
    return CryptoPricesFeed(
        prices=[found[symbol] for symbol in symbols if symbol in found],
        unavailable=[symbol for symbol in symbols if symbol not in found],
        fetched_at=datetime.now(UTC),
    )


@router.get("/crypto-prices", response_model=CryptoPricesFeed, dependencies=[Depends(require_feed_secret)])
async def crypto_prices(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    symbols: Annotated[str | None, Query(max_length=300)] = None,
) -> CryptoPricesFeed:
    basket = parse_symbols(symbols)
    key = "kasgate:feed:crypto-prices:v1:" + ",".join(sorted(basket))
    cached = await _cache_get(redis, key, CryptoPricesFeed)
    if cached is not None:
        return cached
    try:
        feed = await fetch_crypto_prices(client, basket)
    except LookupError as exc:
        raise _error(503, "price sources are unavailable") from exc
    if not feed.unavailable:
        await _cache_set(redis, key, feed, CRYPTO_CACHE_TTL_SECONDS)
    return feed


# ---------------------------------------------------------------- kaspa-tx


class KaspaTxOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    address: str | None
    amount_sompi: NonNegativeInt
    amount_kas: KasAmount

    @field_serializer("amount_kas")
    def _kas(self, value: Decimal) -> str:
        return format(value, "f")


class KaspaTxFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    network: str
    txid: str
    is_accepted: bool
    block_time: int | None
    accepting_block_hash: str | None
    accepting_block_blue_score: int | None
    mass: int | None
    inputs_count: int
    outputs_count: int
    total_output_sompi: NonNegativeInt
    total_output_kas: KasAmount
    outputs: list[KaspaTxOutput]
    fetched_at: datetime

    @field_serializer("total_output_kas")
    def _kas(self, value: Decimal) -> str:
        return format(value, "f")


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def sompi_as_kas(sompi: int) -> Decimal:
    return Decimal(sompi) / Decimal(SOMPI_PER_KAS)


def parse_kaspa_tx(payload: Any, txid: str, network: str) -> KaspaTxFeed:
    if not isinstance(payload, dict):
        raise ValueError("unexpected transaction reply")
    raw_outputs = payload.get("outputs") or []
    raw_inputs = payload.get("inputs") or []
    if not isinstance(raw_outputs, list) or not isinstance(raw_inputs, list):
        raise ValueError("unexpected transaction reply")
    outputs: list[KaspaTxOutput] = []
    total = 0
    for entry in raw_outputs:
        if not isinstance(entry, dict):
            raise ValueError("unexpected output entry")
        amount = _opt_int(entry.get("amount"))
        if amount is None or amount < 0:
            raise ValueError("unexpected output amount")
        address = entry.get("script_public_key_address")
        outputs.append(
            KaspaTxOutput(
                address=address if isinstance(address, str) else None,
                amount_sompi=amount,
                amount_kas=sompi_as_kas(amount),
            )
        )
        total += amount
    block_hash = payload.get("accepting_block_hash")
    return KaspaTxFeed(
        network=network,
        txid=txid,
        is_accepted=payload.get("is_accepted") is True,
        block_time=_opt_int(payload.get("block_time")),
        accepting_block_hash=block_hash if isinstance(block_hash, str) and block_hash else None,
        accepting_block_blue_score=_opt_int(payload.get("accepting_block_blue_score")),
        mass=_opt_int(payload.get("mass")),
        inputs_count=len(raw_inputs),
        outputs_count=len(outputs),
        total_output_sompi=total,
        total_output_kas=sompi_as_kas(total),
        outputs=outputs,
        fetched_at=datetime.now(UTC),
    )


@router.get("/kaspa-tx", response_model=KaspaTxFeed, dependencies=[Depends(require_feed_secret)])
async def kaspa_tx(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    txid: Annotated[str, Query()],
) -> KaspaTxFeed:
    if not _TXID_RE.fullmatch(txid):
        raise _error(422, "txid must be 64 hexadecimal characters")
    txid = txid.lower()
    network = get_settings().kaspa_network
    base = PUBLIC_API_BY_NETWORK.get(network)
    if base is None:
        raise _error(503, "no public Kaspa API is configured for this network")
    key = f"kasgate:feed:kaspa-tx:v1:{network}:{txid}"
    cached = await _cache_get(redis, key, KaspaTxFeed)
    if cached is not None:
        return cached
    try:
        response = await client.get(
            f"{base}/transactions/{txid}",
            params={"inputs": "true", "outputs": "true", "resolve_previous_outpoints": "light"},
            timeout=UTILITY_FETCH_TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException as exc:
        raise _error(504, "Kaspa transaction source did not answer in time") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise _error(502, "Kaspa transaction source is unavailable") from exc
    if response.status_code == 404:
        raise _error(404, "transaction not found")
    if response.status_code != 200:
        raise _error(502, "Kaspa transaction source is unavailable")
    try:
        feed = parse_kaspa_tx(response.json(), txid, network)
    except (ValueError, ValidationError) as exc:
        raise _error(502, "Kaspa transaction source returned an unexpected reply") from exc
    ttl = KASPA_TX_ACCEPTED_TTL_SECONDS if feed.is_accepted else KASPA_TX_UNACCEPTED_TTL_SECONDS
    await _cache_set(redis, key, feed, ttl)
    return feed


# ---------------------------------------------------------------- dns-whois


class DnsRecords(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    a: list[str]
    aaaa: list[str]
    mx: list[str]
    txt: list[str]
    ns: list[str]


class RdapInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    registrar: str | None
    status: list[str]
    created: str | None
    updated: str | None
    expires: str | None
    nameservers: list[str]


class DnsWhoisFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain: str
    dns: DnsRecords
    rdap: RdapInfo | None
    fetched_at: datetime


def normalize_domain(raw: str) -> str:
    stripped = raw.strip()
    domain = stripped.lower()
    if domain.endswith("."):
        domain = domain[:-1]
    if not domain or len(domain) > 253 or any(ch.isspace() for ch in stripped):
        raise _error(422, "domain is not valid")
    try:
        ipaddress.ip_address(domain.strip("[]"))
    except ValueError:
        pass
    else:
        raise _error(422, "domain may not be an IP address")
    labels = domain.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.fullmatch(label) for label in labels):
        raise _error(422, "domain is not valid")
    if labels[-1].isdigit():
        raise _error(422, "domain may not be an IP address")
    return domain


def _doh_answers(payload: Any, record_type: str) -> list[str]:
    if not isinstance(payload, dict):
        raise ValueError("unexpected DNS reply")
    status = payload.get("Status")
    if status not in (0, 3):  # NOERROR or NXDOMAIN
        raise ValueError(f"DNS resolver status {status}")
    answers = payload.get("Answer") or []
    if not isinstance(answers, list):
        raise ValueError("unexpected DNS reply")
    values: list[str] = []
    for answer in answers:
        if not isinstance(answer, dict) or _DNS_TYPE_CODES.get(_opt_int(answer.get("type")) or -1) != record_type:
            continue
        data = answer.get("data")
        if isinstance(data, str):
            values.append(data)
    return values


async def _doh_query(client: httpx.AsyncClient, domain: str, record_type: str) -> list[str]:
    last_error: Exception | None = None
    for url in (DOH_CLOUDFLARE_URL, DOH_GOOGLE_URL):
        try:
            response = await client.get(
                url,
                params={"name": domain, "type": record_type},
                headers={"Accept": "application/dns-json"},
                timeout=UTILITY_FETCH_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return _doh_answers(response.json(), record_type)
        except (httpx.HTTPError, ValueError) as exc:
            last_error = exc
    raise LookupError(f"DNS lookup for {record_type} failed") from last_error


def _vcard_name(entity: dict[str, Any]) -> str | None:
    vcard = entity.get("vcardArray")
    if isinstance(vcard, list) and len(vcard) == 2 and isinstance(vcard[1], list):
        for item in vcard[1]:
            if isinstance(item, list) and len(item) >= 4 and item[0] == "fn" and isinstance(item[3], str):
                return item[3]
    return None


def parse_rdap(payload: Any) -> RdapInfo:
    if not isinstance(payload, dict):
        raise ValueError("unexpected RDAP reply")
    registrar: str | None = None
    for entity in payload.get("entities") or []:
        if isinstance(entity, dict) and "registrar" in (entity.get("roles") or []):
            registrar = _vcard_name(entity)
            if registrar is None:
                for sub in entity.get("entities") or []:
                    if isinstance(sub, dict):
                        registrar = _vcard_name(sub)
                        if registrar:
                            break
            break
    events: dict[str, str] = {}
    for event in payload.get("events") or []:
        if isinstance(event, dict) and isinstance(event.get("eventAction"), str):
            date = event.get("eventDate")
            if isinstance(date, str):
                events.setdefault(event["eventAction"], date)
    nameservers = [
        ns["ldhName"].lower()
        for ns in payload.get("nameservers") or []
        if isinstance(ns, dict) and isinstance(ns.get("ldhName"), str)
    ]
    status = [s for s in payload.get("status") or [] if isinstance(s, str)]
    return RdapInfo(
        registrar=registrar,
        status=status,
        created=events.get("registration"),
        updated=events.get("last changed") or events.get("last update of RDAP database"),
        expires=events.get("expiration"),
        nameservers=nameservers,
    )


async def _read_rdap_body(response: httpx.Response) -> bytes | None:
    if not _is_identity_encoded(response):
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > RDAP_MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_rdap(client: httpx.AsyncClient, domain: str) -> RdapInfo | None:
    """RDAP lookup following a few redirects by hand. Any failure yields None (never fails the endpoint).

    Every hop must be https and resolve to a public address, and bodies are read raw (no decompression) with a
    1 MiB cap.
    """
    url = RDAP_URL + domain
    try:
        async with asyncio.timeout(UTILITY_FETCH_TIMEOUT_SECONDS):
            for _ in range(RDAP_MAX_REDIRECTS + 1):
                if urlsplit(url).scheme != "https":
                    return None
                await ensure_public_target(url)
                request = client.build_request(
                    "GET",
                    url,
                    headers={"Accept": "application/rdap+json", "Accept-Encoding": "identity"},
                    timeout=httpx.Timeout(UTILITY_FETCH_TIMEOUT_SECONDS),
                )
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.status_code in _REDIRECT_STATUSES and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"])
                        continue
                    if response.status_code != 200:
                        return None
                    body = await _read_rdap_body(response)
                    if body is None:
                        return None
                    return parse_rdap(json.loads(body))
                finally:
                    await response.aclose()
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL, UrlFetchError, ValueError, OSError):
        logger.info("RDAP lookup failed for %s", domain, exc_info=True)
    return None


async def fetch_dns_whois(client: httpx.AsyncClient, domain: str) -> DnsWhoisFeed:
    results = await asyncio.gather(
        *(_doh_query(client, domain, record_type) for record_type in DNS_RECORD_TYPES),
        fetch_rdap(client, domain),
        return_exceptions=True,
    )
    rdap_result = results[-1]
    records: dict[str, list[str]] = {}
    failures = 0
    for record_type, result in zip(DNS_RECORD_TYPES, results[:-1], strict=True):
        if isinstance(result, BaseException):
            failures += 1
            records[record_type] = []
        else:
            records[record_type] = [str(v) for v in result] if isinstance(result, list) else []
    if failures == len(DNS_RECORD_TYPES):
        raise LookupError("DNS resolvers are unavailable")
    return DnsWhoisFeed(
        domain=domain,
        dns=DnsRecords(a=records["A"], aaaa=records["AAAA"], mx=records["MX"], txt=records["TXT"], ns=records["NS"]),
        rdap=rdap_result if isinstance(rdap_result, RdapInfo) else None,
        fetched_at=datetime.now(UTC),
    )


@router.get("/dns-whois", response_model=DnsWhoisFeed, dependencies=[Depends(require_feed_secret)])
async def dns_whois(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    domain: Annotated[str, Query(max_length=300)],
) -> DnsWhoisFeed:
    name = normalize_domain(domain)
    key = f"kasgate:feed:dns-whois:v1:{name}"
    cached = await _cache_get(redis, key, DnsWhoisFeed)
    if cached is not None:
        return cached
    try:
        feed = await fetch_dns_whois(client, name)
    except LookupError as exc:
        raise _error(502, "DNS resolvers are unavailable") from exc
    await _cache_set(redis, key, feed, DNS_CACHE_TTL_SECONDS)
    return feed


# ---------------------------------------------------------------- weather


class WeatherLocation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None
    country: str | None
    admin1: str | None
    latitude: float
    longitude: float
    timezone: str | None


class WeatherCurrent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    temperature_c: FiniteFloat | None
    apparent_temperature_c: FiniteFloat | None
    humidity_pct: FiniteFloat | None
    wind_speed_kmh: FiniteFloat | None
    weather_code: int | None
    weather_description: str | None
    is_day: bool | None
    time: str | None


class WeatherDay(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    date: str
    weather_code: int | None
    weather_description: str | None
    temp_max_c: FiniteFloat | None
    temp_min_c: FiniteFloat | None
    precipitation_mm: FiniteFloat | None
    precipitation_probability_pct: FiniteFloat | None
    wind_speed_max_kmh: FiniteFloat | None


class WeatherFeed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    location: WeatherLocation
    current: WeatherCurrent
    daily: list[WeatherDay]
    fetched_at: datetime


def weather_description(code: int | None) -> str | None:
    if code is None:
        return None
    return WMO_DESCRIPTIONS.get(code, "Unknown")


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _at(values: Any, index: int) -> Any:
    if isinstance(values, list) and index < len(values):
        return values[index]
    return None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


async def geocode_city(client: httpx.AsyncClient, city: str) -> dict[str, Any] | None:
    response = await client.get(
        GEOCODING_URL, params={"name": city, "count": "1"}, timeout=UTILITY_FETCH_TIMEOUT_SECONDS
    )
    response.raise_for_status()
    payload = response.json()
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None
    first: dict[str, Any] = results[0]
    if _num(first.get("latitude")) is None or _num(first.get("longitude")) is None:
        return None
    return first


def parse_weather(payload: Any, location: WeatherLocation) -> WeatherFeed:
    if not isinstance(payload, dict):
        raise ValueError("unexpected forecast reply")
    raw_current = payload.get("current")
    raw_daily = payload.get("daily")
    current: dict[str, Any] = raw_current if isinstance(raw_current, dict) else {}
    daily: dict[str, Any] = raw_daily if isinstance(raw_daily, dict) else {}
    code = _opt_int(current.get("weather_code"))
    is_day = current.get("is_day")
    days: list[WeatherDay] = []
    raw_dates = daily.get("time")
    dates: list[Any] = raw_dates if isinstance(raw_dates, list) else []
    for index, date in enumerate(dates[:7]):
        day_code = _opt_int(_at(daily.get("weather_code"), index))
        days.append(
            WeatherDay(
                date=str(date),
                weather_code=day_code,
                weather_description=weather_description(day_code),
                temp_max_c=_num(_at(daily.get("temperature_2m_max"), index)),
                temp_min_c=_num(_at(daily.get("temperature_2m_min"), index)),
                precipitation_mm=_num(_at(daily.get("precipitation_sum"), index)),
                precipitation_probability_pct=_num(_at(daily.get("precipitation_probability_max"), index)),
                wind_speed_max_kmh=_num(_at(daily.get("wind_speed_10m_max"), index)),
            )
        )
    return WeatherFeed(
        location=location.model_copy(update={"timezone": _str_or_none(payload.get("timezone")) or location.timezone}),
        current=WeatherCurrent(
            temperature_c=_num(current.get("temperature_2m")),
            apparent_temperature_c=_num(current.get("apparent_temperature")),
            humidity_pct=_num(current.get("relative_humidity_2m")),
            wind_speed_kmh=_num(current.get("wind_speed_10m")),
            weather_code=code,
            weather_description=weather_description(code),
            is_day=bool(is_day) if isinstance(is_day, int | bool) else None,
            time=_str_or_none(current.get("time")),
        ),
        daily=days,
        fetched_at=datetime.now(UTC),
    )


async def fetch_weather(client: httpx.AsyncClient, location: WeatherLocation) -> WeatherFeed:
    response = await client.get(
        FORECAST_URL,
        params={
            "latitude": str(location.latitude),
            "longitude": str(location.longitude),
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,is_day,weather_code,wind_speed_10m",
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                "precipitation_probability_max,wind_speed_10m_max"
            ),
            "forecast_days": "7",
            "timezone": "auto",
        },
        timeout=UTILITY_FETCH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return parse_weather(response.json(), location)


@router.get("/weather", response_model=WeatherFeed, dependencies=[Depends(require_feed_secret)])
async def weather(
    redis: Annotated[Redis, Depends(get_redis)],
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    city: Annotated[str | None, Query(max_length=200)] = None,
    lat: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    lon: Annotated[float | None, Query(allow_inf_nan=False)] = None,
) -> WeatherFeed:
    city_name = city.strip() if city is not None else None
    if city_name is not None:
        if not 1 <= len(city_name) <= 100:
            raise _error(422, "city must be 1-100 characters")
        if lat is not None or lon is not None:
            raise _error(422, "provide either city or lat and lon, not both")
    else:
        if lat is None or lon is None:
            raise _error(422, "provide city or both lat and lon")
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise _error(422, "lat must be within -90..90 and lon within -180..180")
    if city_name is not None:
        key = "kasgate:feed:weather:v1:city:" + _digest(city_name.lower())
    else:
        key = f"kasgate:feed:weather:v1:geo:{lat:.4f},{lon:.4f}"
    cached = await _cache_get(redis, key, WeatherFeed)
    if cached is not None:
        return cached
    try:
        if city_name is not None:
            place = await geocode_city(client, city_name)
            if place is None:
                raise _error(404, "city not found")
            location = WeatherLocation(
                name=_str_or_none(place.get("name")) or city_name,
                country=_str_or_none(place.get("country")),
                admin1=_str_or_none(place.get("admin1")),
                latitude=float(place["latitude"]),
                longitude=float(place["longitude"]),
                timezone=_str_or_none(place.get("timezone")),
            )
        else:
            if lat is None or lon is None:
                raise _error(422, "provide city or both lat and lon")
            location = WeatherLocation(name=None, country=None, admin1=None, latitude=lat, longitude=lon, timezone=None)
        feed = await fetch_weather(client, location)
    except HTTPException:
        raise
    except httpx.TimeoutException as exc:
        raise _error(504, "weather source did not answer in time") from exc
    except (httpx.HTTPError, ValueError, OSError) as exc:
        raise _error(502, "weather source is unavailable") from exc
    await _cache_set(redis, key, feed, WEATHER_CACHE_TTL_SECONDS)
    return feed
