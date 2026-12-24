"""Directory Utility Pack tests: SSRF, IP pinning, zip-bomb, XXE, PDF-bomb, proxy, and migration 0035."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import importlib.util
import io
import os
import socket
import sys
import zlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from pypdf import PdfWriter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app import security, utility_pack
from app.config import get_settings
from app.feeds import FEED_AUTH_HEADER
from app.utility_pack import (
    BUILTIN_DIRECTORY_CATEGORIES,
    DIRECTORY_UTILITY_PACK_CATALOG,
    SsrfEnforcingProxy,
    TlsAudit,
    UrlFetchError,
    fetch_public_resource,
)
from tests.conftest import PgServer, Upstream, alembic_config

SECRET = "feed-secret-0123456789abcdef0123456789abcdef"

NEW_ENDPOINTS = [
    "/internal/feeds/url-screenshot?url=https://public.example/",
    "/internal/feeds/pdf-to-markdown?url=https://public.example/doc.pdf",
    "/internal/feeds/domain-security?domain=public.example",
    "/internal/feeds/rss-to-json?url=https://public.example/feed.xml",
    "/internal/feeds/web-metadata?url=https://public.example/",
]


@pytest.fixture(autouse=True)
def feed_secret(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with monkeypatch.context() as scoped:
        scoped.setenv("FEED_SECRET", SECRET)
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Resolve public hostnames to 93.184.216.34 unless overridden by a test."""
    table: dict[str, list[str]] = {}

    async def getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        bare = host.strip("[]")
        addresses = table.get(bare)
        if addresses is None:
            import ipaddress

            try:
                ipaddress.ip_address(bare)
                addresses = [bare]
            except ValueError:
                addresses = ["93.184.216.34"]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(security, "_getaddrinfo", getaddrinfo)
    return table


def _headers() -> dict[str, str]:
    return {FEED_AUTH_HEADER: SECRET}


def _make_sample_pdf(pages: list[str], *, title: str = "Sample Report", author: str = "KasGate") -> bytes:
    """Create a valid PDF with real text streams using pypdf."""
    writer = PdfWriter()
    writer.add_metadata({"/Title": title, "/Author": author})
    for text_content in pages:
        page = writer.add_blank_page(width=612, height=792)
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        font_ref = writer._add_object(font_dict)
        resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
        page[NameObject("/Resources")] = resources

        lines = text_content.splitlines()
        ops = ["BT", "/F1 12 Tf", "72 720 Td", "16 TL"]
        for idx, line in enumerate(lines):
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if idx == 0:
                ops.append(f"({escaped}) Tj")
            else:
                ops.append(f"T* ({escaped}) Tj")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(ops).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- auth


@pytest.mark.parametrize("path", NEW_ENDPOINTS)
async def test_all_new_utility_pack_endpoints_require_feed_secret(
    client: httpx.AsyncClient, upstream: Upstream, path: str
) -> None:
    assert (await client.get(path)).status_code == 404
    assert (await client.get(path, headers={FEED_AUTH_HEADER: "wrong"})).status_code == 404
    assert upstream.requests == []


# ---------------------------------------------------------------- SSRF, IP pinning, redirects


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://public.example/file",
        "gopher://public.example/",
        "javascript:alert(1)",
        "data:text/html,<h1>x</h1>",
        "https://user:pass@public.example/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://localhost/",
        "http://service.internal/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://[fc00::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:10.0.0.1]/",
        "https://public.example:8080/",
        "https://public.example:22/",
    ],
)
async def test_ssrf_blocks_forbidden_urls_schemes_ports_and_ips(
    client: httpx.AsyncClient, upstream: Upstream, bad_url: str
) -> None:
    res = await client.get("/internal/feeds/rss-to-json", params={"url": bad_url}, headers=_headers())
    assert res.status_code == 422, f"expected 422 for {bad_url}, got {res.status_code}: {res.text}"
    assert upstream.requests == []


@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["100.64.0.10"],
        ["::ffff:127.0.0.1"],
        ["::ffff:169.254.169.254"],
        ["93.184.216.34", "10.0.0.5"],  # mixed public + private must fail closed
    ],
)
async def test_ssrf_blocks_dns_resolving_to_non_public_ip(
    client: httpx.AsyncClient,
    upstream: Upstream,
    fake_dns: dict[str, list[str]],
    resolved_ips: list[str],
) -> None:
    fake_dns["rebind.example"] = resolved_ips
    res = await client.get(
        "/internal/feeds/web-metadata",
        params={"url": "https://rebind.example/"},
        headers=_headers(),
    )
    assert res.status_code == 422
    assert upstream.requests == []


async def test_redirect_to_private_ip_is_blocked(
    client: httpx.AsyncClient,
    upstream: Upstream,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    upstream.handler = handle
    res = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/redirect"},
        headers=_headers(),
    )
    assert res.status_code == 422
    assert len(upstream.requests) == 1


async def test_excessive_redirects_and_loops_are_blocked(
    client: httpx.AsyncClient,
    upstream: Upstream,
) -> None:
    def handle_chain(request: httpx.Request) -> httpx.Response:
        idx = int(request.url.path.lstrip("/") or "0")
        return httpx.Response(302, headers={"location": f"https://public.example/{idx + 1}"})

    upstream.handler = handle_chain
    res = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/0"},
        headers=_headers(),
    )
    assert res.status_code == 422
    assert "redirected" in res.json()["detail"]

    def handle_loop(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://public.example/loop"})

    upstream.handler = handle_loop
    res_loop = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/loop"},
        headers=_headers(),
    )
    assert res_loop.status_code == 422
    assert "loop" in res_loop.json()["detail"]


async def test_fetch_public_resource_records_pinned_ip(fake_dns: dict[str, list[str]]) -> None:
    fake_dns["pinned.example"] = ["93.184.216.34"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ok", headers={"content-type": "text/plain"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        res = await fetch_public_resource(c, "https://pinned.example/test")
    assert res.resolved_ip == "93.184.216.34"
    assert res.body == b"ok"


# ---------------------------------------------------------------- zip-bomb defense


async def test_zip_bomb_decompressed_limit_rejects_small_gzip_payload() -> None:
    # 512 KiB of zeroes compresses to < 1 KiB, but exceeds a 64 KiB decompressed cap.
    raw_bomb = gzip.compress(b"A" * (512 * 1024))
    assert len(raw_bomb) < 4096

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(raw_bomb),
            headers={"content-encoding": "gzip", "content-type": "application/xml"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(UrlFetchError) as exc_info:
            await fetch_public_resource(
                c,
                "https://public.example/bomb.xml",
                max_wire_bytes=64 * 1024,
                max_body_bytes=64 * 1024,
            )
    assert exc_info.value.status_code == 422
    assert "decompressed" in exc_info.value.detail


async def test_deflate_and_unsupported_encoding_handling() -> None:
    compressed = zlib.compress(b"<rss><channel><title>Hi</title></channel></rss>")

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(compressed),
            headers={"content-encoding": "deflate", "content-type": "application/xml"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as c:
        res = await fetch_public_resource(c, "https://public.example/deflate.xml")
    assert b"<title>Hi</title>" in res.body

    def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(b"brotli-bytes"),
            headers={"content-encoding": "br"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_handler)) as c:
        with pytest.raises(UrlFetchError) as exc_info:
            await fetch_public_resource(c, "https://public.example/br.xml")
    assert exc_info.value.status_code == 502


# ---------------------------------------------------------------- url-screenshot + SSRF proxy


@pytest.mark.parametrize(
    "raw_request",
    [
        b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n",
        b"CONNECT [::1]:443 HTTP/1.1\r\nHost: [::1]:443\r\n\r\n",
        b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n",
        b"CONNECT [::ffff:127.0.0.1]:443 HTTP/1.1\r\nHost: [::ffff:127.0.0.1]:443\r\n\r\n",
        b"CONNECT 10.0.0.1:80 HTTP/1.1\r\nHost: 10.0.0.1:80\r\n\r\n",
        b"CONNECT 100.64.0.1:443 HTTP/1.1\r\nHost: 100.64.0.1:443\r\n\r\n",
        b"CONNECT public.example:22 HTTP/1.1\r\nHost: public.example:22\r\n\r\n",
        b"GET http://169.254.169.254/latest/meta-data/ HTTP/1.1\r\nHost: 169.254.169.254\r\n\r\n",
        b"GET http://127.0.0.1:8000/internal/feeds/kas-price HTTP/1.1\r\nHost: 127.0.0.1:8000\r\n\r\n",
    ],
)
async def test_chromium_ssrf_proxy_blocks_internal_targets(raw_request: bytes) -> None:
    async with SsrfEnforcingProxy() as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        try:
            writer.write(raw_request)
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(4096), timeout=3.0)
        finally:
            writer.close()
            await writer.wait_closed()
        assert reply.startswith(b"HTTP/1.1 403 Forbidden"), reply
        assert len(proxy.blocked_targets) == 1
        assert proxy.allowed_targets == []


async def test_url_screenshot_png_and_pdf_with_mock_renderer(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    fake_pdf = b"%PDF-1.4\n%fake\n"
    seen_proxy_ports: list[int] = []

    async def fake_render(
        url: str,
        *,
        fmt: str,
        width: int,
        height: int,
        full_page: bool,
        proxy_port: int,
        timeout_seconds: float = 20.0,
    ) -> bytes:
        assert proxy_port > 0
        seen_proxy_ports.append(proxy_port)
        return fake_pdf if fmt == "pdf" else fake_png

    monkeypatch.setattr(utility_pack, "_render_with_chromium", fake_render)

    png_res = await client.get(
        "/internal/feeds/url-screenshot",
        params={"url": "https://public.example/", "format": "png", "width": 1024, "height": 768},
        headers=_headers(),
    )
    assert png_res.status_code == 200, png_res.text
    png_data = png_res.json()
    assert png_data["format"] == "png"
    assert png_data["content_type"] == "image/png"
    assert png_data["width"] == 1024
    assert png_data["height"] == 768
    assert png_data["bytes"] == len(fake_png)
    assert png_data["sha256"] == hashlib.sha256(fake_png).hexdigest()
    assert base64.b64decode(png_data["data_base64"]) == fake_png

    pdf_res = await client.get(
        "/internal/feeds/url-screenshot",
        params={"url": "https://public.example/", "format": "pdf"},
        headers=_headers(),
    )
    assert pdf_res.status_code == 200, pdf_res.text
    pdf_data = pdf_res.json()
    assert pdf_data["format"] == "pdf"
    assert pdf_data["content_type"] == "application/pdf"
    assert pdf_data["sha256"] == hashlib.sha256(fake_pdf).hexdigest()
    assert len(seen_proxy_ports) == 2


async def test_url_screenshot_rejects_oversized_and_timeout(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def huge_render(*args: Any, **kwargs: Any) -> bytes:
        return b"x" * (utility_pack.SCREENSHOT_MAX_OUTPUT_BYTES + 1)

    monkeypatch.setattr(utility_pack, "_render_with_chromium", huge_render)
    res_huge = await client.get(
        "/internal/feeds/url-screenshot",
        params={"url": "https://public.example/huge"},
        headers=_headers(),
    )
    assert res_huge.status_code == 422

    async def timeout_render(*args: Any, **kwargs: Any) -> bytes:
        raise UrlFetchError(504, "headless browser render timed out")

    monkeypatch.setattr(utility_pack, "_render_with_chromium", timeout_render)
    res_to = await client.get(
        "/internal/feeds/url-screenshot",
        params={"url": "https://public.example/slow"},
        headers=_headers(),
    )
    assert res_to.status_code == 504


# ---------------------------------------------------------------- pdf-to-markdown


async def test_pdf_to_markdown_extracts_text_tables_metadata_and_truncates(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    pdf_bytes = _make_sample_pdf(
        [
            "Quarterly Summary\nMetric | Value\nUptime | 99.9%\nLatency | 42ms",
            "Page two content",
            "Page three content",
        ],
        title="Q4 Report",
        author="Research Team",
    )
    upstream.handler = lambda req: httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})

    res = await client.get(
        "/internal/feeds/pdf-to-markdown",
        params={"url": "https://public.example/report.pdf", "max_pages": 2},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["page_count"] == 3
    assert data["pages_extracted"] == 2
    assert data["truncated"] is True
    assert "## Page 1" in data["markdown"]
    assert "Quarterly Summary" in data["markdown"]
    assert "## Page 3" not in data["markdown"]
    assert data["metadata"]["title"] == "Q4 Report"
    assert data["metadata"]["author"] == "Research Team"
    assert len(data["tables"]) == 1
    assert data["tables"][0]["headers"] == ["Metric", "Value"]
    assert data["tables"][0]["rows"] == [["Uptime", "99.9%"], ["Latency", "42ms"]]


async def test_pdf_to_markdown_rejects_non_pdf_oversized_and_timeout(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream.handler = lambda req: httpx.Response(200, content=b"<html>not a pdf</html>")
    res_bad = await client.get(
        "/internal/feeds/pdf-to-markdown",
        params={"url": "https://public.example/fake.pdf"},
        headers=_headers(),
    )
    assert res_bad.status_code == 422
    assert "valid PDF" in res_bad.json()["detail"]

    upstream.handler = lambda req: httpx.Response(
        200,
        content=b"%PDF-1.4",
        headers={"content-length": str(utility_pack.PDF_MAX_BYTES + 10)},
    )
    res_big = await client.get(
        "/internal/feeds/pdf-to-markdown",
        params={"url": "https://public.example/huge.pdf"},
        headers=_headers(),
    )
    assert res_big.status_code == 422

    # Timeout / PDF-bomb guard
    valid_pdf = _make_sample_pdf(["hello"])
    upstream.handler = lambda req: httpx.Response(200, content=valid_pdf)
    monkeypatch.setattr(utility_pack, "PDF_PARSE_TIMEOUT_SECONDS", 0.05)

    def slow_parse(*args: Any, **kwargs: Any) -> Any:
        import time

        time.sleep(0.25)
        return (1, 1, False, "", [], utility_pack.PdfMetadata())

    monkeypatch.setattr(utility_pack, "_parse_pdf_sync", slow_parse)
    res_to = await client.get(
        "/internal/feeds/pdf-to-markdown",
        params={"url": "https://public.example/bomb.pdf"},
        headers=_headers(),
    )
    assert res_to.status_code == 504


# ---------------------------------------------------------------- domain-security


async def test_domain_security_audits_tls_headers_and_dns_auth(
    client: httpx.AsyncClient,
    upstream: Upstream,
    fake_dns: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_dns["secure.example"] = ["1.1.1.1"]
    inspected: list[tuple[str, str]] = []

    async def fake_tls(domain: str, pinned_ip: str) -> TlsAudit:
        inspected.append((domain, pinned_ip))
        now = datetime.now(UTC)
        return TlsAudit(
            verified=True,
            subject="CN=secure.example",
            issuer="CN=Test CA",
            sans=["secure.example", "www.secure.example"],
            not_before=now - timedelta(days=30),
            not_after=now + timedelta(days=60),
            days_until_expiry=60,
            tls_version="TLSv1.3",
            expired=False,
        )

    monkeypatch.setattr(utility_pack, "_inspect_tls_cert", fake_tls)

    def handle(request: httpx.Request) -> httpx.Response:
        if "dns-query" in str(request.url):
            name = request.url.params.get("name", "")
            if name == "secure.example":
                return httpx.Response(200, json={"Status": 0, "Answer": [{"type": 16, "data": '"v=spf1 -all"'}]})
            if name == "_dmarc.secure.example":
                return httpx.Response(200, json={"Status": 0, "Answer": [{"type": 16, "data": '"v=DMARC1; p=reject"'}]})
            if name == "s1._domainkey.secure.example":
                return httpx.Response(
                    200, json={"Status": 0, "Answer": [{"type": 16, "data": '"v=DKIM1; k=rsa; p=ABC"'}]}
                )
            return httpx.Response(200, json={"Status": 3, "Answer": []})
        return httpx.Response(
            200,
            content=b"<html>ok</html>",
            headers={
                "strict-transport-security": "max-age=31536000; includeSubDomains",
                "content-security-policy": "default-src 'self'",
                "x-frame-options": "DENY",
                "x-content-type-options": "nosniff",
                "referrer-policy": "no-referrer",
                "permissions-policy": "geolocation=()",
            },
        )

    upstream.handler = handle

    res = await client.get(
        "/internal/feeds/domain-security",
        params={"domain": "secure.example", "dkim_selector": "s1"},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert inspected == [("secure.example", "1.1.1.1")]
    assert data["resolved_ip"] == "1.1.1.1"
    assert data["tls"]["verified"] is True
    assert data["tls"]["tls_version"] == "TLSv1.3"
    assert data["tls"]["expired"] is False
    assert data["security_headers"]["strict_transport_security"] == "max-age=31536000; includeSubDomains"
    assert data["security_headers"]["x_frame_options"] == "DENY"
    assert data["dns_auth"]["spf"]["present"] is True
    assert data["dns_auth"]["dmarc"]["present"] is True
    assert data["dns_auth"]["dkim"]["present"] is True


async def test_domain_security_rejects_bad_domains_selectors_and_private_ips(
    client: httpx.AsyncClient, fake_dns: dict[str, list[str]]
) -> None:
    for bad in ("127.0.0.1", "localhost", "printer.local", "service.internal"):
        r = await client.get("/internal/feeds/domain-security", params={"domain": bad}, headers=_headers())
        assert r.status_code == 422

    r_sel = await client.get(
        "/internal/feeds/domain-security",
        params={"domain": "public.example", "dkim_selector": "bad..selector!"},
        headers=_headers(),
    )
    assert r_sel.status_code == 422

    fake_dns["private.example"] = ["10.0.0.42"]
    r_priv = await client.get(
        "/internal/feeds/domain-security",
        params={"domain": "private.example"},
        headers=_headers(),
    )
    assert r_priv.status_code == 422


# ---------------------------------------------------------------- rss-to-json + XXE / billion-laughs


async def test_rss_to_json_parses_rss2_atom_and_rdf(client: httpx.AsyncClient, upstream: Upstream) -> None:
    rss2 = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>KasGate Blog</title><link>https://public.example/</link><description>Updates</description>
      <item><title>First</title><link>https://public.example/1</link><description>One</description><guid>1</guid><category>tech</category></item>
      <item><title>Second</title><link>https://public.example/2</link><description>Two</description><guid>2</guid></item>
    </channel></rss>"""
    upstream.handler = lambda req: httpx.Response(200, content=rss2, headers={"content-type": "application/rss+xml"})
    r1 = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/rss.xml", "limit": 1},
        headers=_headers(),
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["feed_type"] == "rss"
    assert d1["item_count"] == 1
    assert d1["items"][0]["title"] == "First"
    assert d1["items"][0]["categories"] == ["tech"]

    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Atom Feed</title><link href="https://public.example/atom" rel="alternate"/>
      <updated>2026-12-24T10:00:00Z</updated>
      <entry>
        <title>Entry A</title><id>urn:a</id><link href="https://public.example/a"/>
        <summary>Sum A</summary><author><name>Alice</name></author>
      </entry>
    </feed>"""
    upstream.handler = lambda req: httpx.Response(200, content=atom, headers={"content-type": "application/atom+xml"})
    r2 = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/atom.xml"},
        headers=_headers(),
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["feed_type"] == "atom"
    assert d2["items"][0]["author"] == "Alice"

    rdf = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
      <channel>
        <title>RDF Feed</title><link>https://public.example/rdf</link><description>RDF desc</description>
      </channel>
      <item rdf:about="https://public.example/r1">
        <title>RDF Item</title><link>https://public.example/r1</link><description>R1</description>
      </item>
    </rdf:RDF>"""
    upstream.handler = lambda req: httpx.Response(200, content=rdf, headers={"content-type": "application/xml"})
    r3 = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": "https://public.example/rdf.xml"},
        headers=_headers(),
    )
    assert r3.status_code == 200, r3.text
    d3 = r3.json()
    assert d3["feed_type"] == "rdf"
    assert d3["items"][0]["title"] == "RDF Item"


@pytest.mark.parametrize(
    "evil_xml",
    [
        # Classic XXE
        b"""<?xml version="1.0"?>
        <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
        <rss><channel><title>&xxe;</title></channel></rss>""",
        # Billion laughs entity expansion bomb
        b"""<?xml version="1.0"?>
        <!DOCTYPE lolz [
          <!ENTITY lol "lol">
          <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
          <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
        ]>
        <rss><channel><title>&lol3;</title></channel></rss>""",
    ],
)
async def test_rss_to_json_rejects_xxe_and_billion_laughs(
    client: httpx.AsyncClient, upstream: Upstream, evil_xml: bytes
) -> None:
    upstream.handler = lambda req: httpx.Response(200, content=evil_xml, headers={"content-type": "application/xml"})
    res = await client.get(
        "/internal/feeds/rss-to-json",
        params={"url": f"https://public.example/evil-{hashlib.sha256(evil_xml).hexdigest()[:8]}.xml"},
        headers=_headers(),
    )
    assert res.status_code == 422
    assert "forbidden" in res.json()["detail"].lower()


# ---------------------------------------------------------------- web-metadata + sitemap XXE


async def test_web_metadata_extracts_html_robots_and_sitemap(client: httpx.AsyncClient, upstream: Upstream) -> None:
    html = b"""<html><head>
      <title>KasGate Portal</title>
      <meta name="description" content="Pay-per-call API gateway">
      <link rel="canonical" href="/home">
      <meta property="og:title" content="KasGate OG">
      <meta name="twitter:card" content="summary_large_image">
      <script type="application/ld+json">{"@context":"https://schema.org","@type":"WebSite","name":"KasGate"}</script>
    </head><body></body></html>"""
    robots = b"User-agent: *\nDisallow: /admin\nAllow: /docs\nSitemap: https://public.example/sitemap-index.xml\n"
    sitemap_index = b"""<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://public.example/sitemap-1.xml</loc></sitemap>
    </sitemapindex>"""
    sitemap_1 = b"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://public.example/docs</loc></url>
      <url><loc>https://public.example/pricing</loc></url>
    </urlset>"""

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, content=robots, headers={"content-type": "text/plain"})
        if path == "/sitemap-index.xml":
            return httpx.Response(200, content=sitemap_index, headers={"content-type": "application/xml"})
        if path == "/sitemap-1.xml":
            return httpx.Response(200, content=sitemap_1, headers={"content-type": "application/xml"})
        return httpx.Response(200, content=html, headers={"content-type": "text/html"})

    upstream.handler = handle

    res = await client.get(
        "/internal/feeds/web-metadata",
        params={"url": "https://public.example/", "include_sitemap": True, "max_sitemap_urls": 10},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["title"] == "KasGate Portal"
    assert data["description"] == "Pay-per-call API gateway"
    assert data["canonical"] == "https://public.example/home"
    assert data["opengraph"]["og:title"] == "KasGate OG"
    assert data["twitter"]["twitter:card"] == "summary_large_image"
    assert data["json_ld"][0]["@type"] == "WebSite"
    assert data["robots"]["disallow_count"] == 1
    assert data["robots"]["allow_count"] == 1
    assert data["sitemap_urls"] == ["https://public.example/docs", "https://public.example/pricing"]

    # include_sitemap=false skips robots/sitemap
    upstream.requests.clear()
    res_no = await client.get(
        "/internal/feeds/web-metadata",
        params={"url": "https://public.example/no-map", "include_sitemap": False},
        headers=_headers(),
    )
    assert res_no.status_code == 200
    assert res_no.json()["robots"] is None
    assert res_no.json()["sitemap_urls"] == []
    assert len(upstream.requests) == 1


async def test_web_metadata_rejects_xxe_in_sitemap(client: httpx.AsyncClient, upstream: Upstream) -> None:
    evil_sitemap = b"""<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <urlset><url><loc>&xxe;</loc></url></urlset>"""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, content=evil_sitemap, headers={"content-type": "application/xml"})
        return httpx.Response(200, content=b"<html><head><title>Hi</title></head></html>")

    upstream.handler = handle
    res = await client.get(
        "/internal/feeds/web-metadata",
        params={"url": "https://public.example/xxe-site", "include_sitemap": True},
        headers=_headers(),
    )
    assert res.status_code == 422


# ---------------------------------------------------------------- migration 0035 + registration script


async def test_migration_0035_normalizes_categories_idempotently(pg_server: PgServer) -> None:
    db_name = "kasgate_mig_0035_test"
    db_url = pg_server.make_url(db_name)
    pg_server.create_database(db_name)
    cfg = alembic_config(db_url)

    # Upgrade to 0034 first and seed the 9 legacy built-in endpoints with messy categories.
    await asyncio.to_thread(command.upgrade, cfg, "0034_pricing_abuse_resistance")
    engine = create_async_engine(db_url, poolclass=NullPool)
    legacy_slugs = [
        ("gatekeeper", "Kaspa"),
        ("kaspa-network", "Blockchain"),
        ("kaspa-address", "Kaspa Data"),
        ("kaspa-tx", "Explorer"),
        ("kas-price", "Finance"),
        ("crypto-prices", "Market Data"),
        ("url-to-markdown", "Scraping"),
        ("dns-whois", "Security"),
        ("weather", "General"),
    ]
    try:
        async with engine.begin() as conn:
            merchant_id = (
                await conn.execute(
                    text(
                        "INSERT INTO merchants (id, kaspa_address, display_name, api_key_hash) "
                        "VALUES (gen_random_uuid(), 'kaspatest:qqqq', 'builtin', repeat('a', 64)) RETURNING id"
                    )
                )
            ).scalar_one()
            for slug, old_cat in legacy_slugs:
                await conn.execute(
                    text(
                        "INSERT INTO endpoints "
                        "(id, merchant_id, name, slug, category, upstream_url, price_sompi, allowed_methods) "
                        "VALUES (gen_random_uuid(), :mid, :name, :slug, :cat, :url, 60000000, ARRAY['GET'])"
                    ),
                    {
                        "mid": merchant_id,
                        "name": slug,
                        "slug": slug,
                        "cat": old_cat,
                        "url": f"https://api.kasgate.app/internal/feeds/{slug}",
                    },
                )

        # Upgrade to 0035
        await asyncio.to_thread(command.upgrade, cfg, "0035_directory_category_cleanup")
        async with engine.connect() as conn:
            rows = dict((await conn.execute(text("SELECT slug, category FROM endpoints"))).all())
        for slug, _ in legacy_slugs:
            assert rows[slug] == BUILTIN_DIRECTORY_CATEGORIES[slug], f"mismatch for {slug}: {rows[slug]}"

        # Downgrade to 0034 and re-upgrade to 0035 (idempotency check)
        await asyncio.to_thread(command.downgrade, cfg, "0034_pricing_abuse_resistance")
        await asyncio.to_thread(command.upgrade, cfg, "0035_directory_category_cleanup")
        async with engine.connect() as conn:
            rows_after = dict((await conn.execute(text("SELECT slug, category FROM endpoints"))).all())
        assert rows_after == rows
    finally:
        await engine.dispose()


def test_registration_script_idempotent_create_update_and_skip() -> None:
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "register_directory_utility_pack.py"
    spec = importlib.util.spec_from_file_location("register_directory_utility_pack", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["register_directory_utility_pack"] = mod
    spec.loader.exec_module(mod)

    # Catalog parity between gateway module and script
    assert {item.slug for item in DIRECTORY_UTILITY_PACK_CATALOG} == {item.slug for item in mod.UTILITY_PACK_ENDPOINTS}

    store: dict[str, dict[str, Any]] = {}
    calls: list[tuple[str, str]] = []

    def fake_http(
        method: str,
        url: str,
        *,
        api_key: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        calls.append((method, url))
        if method == "GET" and url.endswith("/v1/endpoints"):
            return 200, list(store.values())
        if method == "POST" and url.endswith("/v1/endpoints"):
            assert payload is not None
            assert payload["price_sompi"] == 60_000_000
            assert payload["upstream_headers"][FEED_AUTH_HEADER] == SECRET
            slug = str(payload["slug"])
            rec = {"id": f"id-{slug}", "slug": slug, **payload}
            store[slug] = rec
            return 201, rec
        if method == "PATCH" and "/v1/endpoints/" in url:
            assert payload is not None
            ep_id = url.rsplit("/", 1)[1]
            slug = ep_id.removeprefix("id-")
            store[slug].update(payload)
            return 200, store[slug]
        return 404, {"detail": "not found"}

    # Dry run makes zero HTTP calls
    dry = mod.register_utility_pack(
        gateway_url="https://api.kasgate.app",
        api_key="kg_test",
        feed_secret=SECRET,
        dry_run=True,
        http_fn=fake_http,
    )
    assert len(dry) == 5
    assert all(r["action"] == "dry_run" for r in dry)
    assert calls == []

    # First run creates all 5
    created = mod.register_utility_pack(
        gateway_url="https://api.kasgate.app",
        api_key="kg_test",
        feed_secret=SECRET,
        http_fn=fake_http,
    )
    assert [r["action"] for r in created] == ["created"] * 5

    # Second run updates all 5 idempotently
    updated = mod.register_utility_pack(
        gateway_url="https://api.kasgate.app",
        api_key="kg_test",
        feed_secret=SECRET,
        http_fn=fake_http,
    )
    assert [r["action"] for r in updated] == ["updated"] * 5

    # Third run with skip_existing skips all 5
    skipped = mod.register_utility_pack(
        gateway_url="https://api.kasgate.app",
        api_key="kg_test",
        feed_secret=SECRET,
        skip_existing=True,
        http_fn=fake_http,
    )
    assert [r["action"] for r in skipped] == ["skipped"] * 5


# ---------------------------------------------------------------- Round 2 regression tests


async def test_chromium_cancellation_kills_process_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "fake-chromium"
    # The fake browser records its pid (which is also its process group id: start_new_session=True) and hangs.
    fake.write_text(f'#!/bin/sh\necho $$ > "{pid_file}"\nexec sleep 60\n')
    fake.chmod(0o755)
    monkeypatch.setattr(utility_pack, "_find_chromium_binary", lambda: str(fake))

    task = asyncio.create_task(
        utility_pack._render_with_chromium(
            "https://public.example/",
            fmt="png",
            width=1280,
            height=800,
            full_page=False,
            proxy_port=1,
            timeout_seconds=30.0,
        )
    )
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.05)
    child_pid = int(pid_file.read_text().strip())
    os.kill(child_pid, 0)  # still running before cancellation

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()

    for _ in range(100):
        try:
            with open(f"/proc/{child_pid}/stat") as fh:  # noqa: ASYNC230
                state = fh.read().rsplit(")", 1)[1].split()[0]
        except OSError:
            break
        if state == "Z":
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(child_pid, 9)
        pytest.fail("headless browser process survived task cancellation")


async def test_chromium_timeout_still_returns_504(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tmp_path / "fake-chromium"
    fake.write_text("#!/bin/sh\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setattr(utility_pack, "_find_chromium_binary", lambda: str(fake))
    with pytest.raises(UrlFetchError) as exc_info:
        await utility_pack._render_with_chromium(
            "https://public.example/",
            fmt="png",
            width=1280,
            height=800,
            full_page=False,
            proxy_port=1,
            timeout_seconds=0.5,
        )
    assert exc_info.value.status_code == 504


def test_parse_sitemap_xml_skips_malformed_loc_entries() -> None:
    urlset = (
        b'<?xml version="1.0"?><urlset>'
        b"<url><loc>http://[invalid/</loc></url>"
        b"<url><loc>https://public.example/ok</loc></url>"
        b"</urlset>"
    )
    pages, children = utility_pack._parse_sitemap_xml(urlset, 50)
    assert pages == ["https://public.example/ok"]
    assert children == []

    index = (
        b'<?xml version="1.0"?><sitemapindex>'
        b"<sitemap><loc>http://[invalid/</loc></sitemap>"
        b"<sitemap><loc>https://public.example/sitemap-1.xml</loc></sitemap>"
        b"</sitemapindex>"
    )
    pages2, children2 = utility_pack._parse_sitemap_xml(index, 50)
    assert pages2 == []
    assert children2 == ["https://public.example/sitemap-1.xml"]


async def test_web_metadata_malformed_sitemap_loc_does_not_raise_500(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    sitemap = (
        b'<?xml version="1.0"?><urlset>'
        b"<url><loc>http://[invalid/</loc></url>"
        b"<url><loc>https://public.example/good</loc></url>"
        b"</urlset>"
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, content=sitemap, headers={"content-type": "application/xml"})
        return httpx.Response(200, content=b"<html><head><title>Hi</title></head></html>")

    upstream.handler = handle
    res = await client.get(
        "/internal/feeds/web-metadata",
        params={"url": "https://public.example/bad-loc", "include_sitemap": "true"},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    assert res.json()["sitemap_urls"] == ["https://public.example/good"]


async def test_plain_http_proxy_rewrites_keep_alive_to_connection_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = bytearray()
    done = asyncio.Event()

    async def upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            received.extend(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            done.set()

    server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
    upstream_port = int(server.sockets[0].getsockname()[1])
    real_open = asyncio.open_connection

    async def fake_open(host: str, port: int, *args: Any, **kwargs: Any) -> Any:
        # Only the proxy's outbound leg targets the pinned public IP; redirect it to the local capture server.
        if host == "127.0.0.1":
            return await real_open(host, port, *args, **kwargs)
        return await real_open("127.0.0.1", upstream_port)

    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    try:
        async with SsrfEnforcingProxy() as proxy:
            reader, writer = await real_open("127.0.0.1", proxy.port)
            writer.write(
                b"GET http://public.example/page HTTP/1.1\r\nHost: public.example\r\n"
                b"Connection: keep-alive\r\nProxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n"
            )
            await writer.drain()
            body = await asyncio.wait_for(reader.read(), timeout=5.0)
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(done.wait(), timeout=5.0)
    finally:
        server.close()
        await server.wait_closed()

    assert body.startswith(b"HTTP/1.1 200 OK")
    head = received.decode("iso-8859-1").lower()
    lines = head.split("\r\n")
    assert lines[0] == "get /page http/1.1"
    assert "connection: close" in lines
    assert not any(line.startswith("connection: keep-alive") for line in lines)
    assert not any(line.startswith("proxy-connection:") for line in lines)
    assert sum(1 for line in lines if line.startswith("connection:")) == 1
    assert "accept: */*" in lines
