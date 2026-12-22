"""Utility feeds under /internal/feeds/*: auth, SSRF guard, conversion, fallbacks and caching (no network)."""

import socket
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app import security
from app.config import get_settings
from app.feeds import FEED_AUTH_HEADER
from tests.conftest import Upstream

SECRET = "feed-secret-0123456789abcdef0123456789abcdef"
HTML_HEADERS = {"content-type": "text/html; charset=utf-8"}
PAGE = r"""<html><head><title>Example Page</title><meta name="description" content="A sample page">
<link rel="canonical" href="https://public.example/canonical"><style>body{color:red}</style></head>
<body><nav><a href="/nav">Nav link</a></nav><h1>Welcome</h1>
<p>Hello <a href="/about">about us</a> and <code>inline()</code>.</p>
<h2>Items</h2><ul><li>alpha</li><li>beta</li></ul><ol><li>first</li><li>second</li></ol>
<blockquote><p>Quoted text</p></blockquote>
<pre><code>print("hi")</code></pre>
<svg><text>svg noise</text></svg><noscript>noscript noise</noscript><script>alert(1)<\/script>
<footer>Footer noise</footer></body></html>"""

ENDPOINTS = [
    "/internal/feeds/url-to-markdown?url=https://public.example/",
    "/internal/feeds/crypto-prices",
    "/internal/feeds/kaspa-tx?txid=" + "ab" * 32,
    "/internal/feeds/dns-whois?domain=example.com",
    "/internal/feeds/weather?lat=21.0&lon=105.8",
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
    """Every hostname resolves to a public address unless the test maps it elsewhere."""
    table: dict[str, list[str]] = {}

    async def getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        bare = host.strip("[]")
        addresses = table.get(bare)
        if addresses is None:
            try:
                import ipaddress

                ipaddress.ip_address(bare)
                addresses = [bare]
            except ValueError:
                addresses = ["93.184.216.34"]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(security, "_getaddrinfo", getaddrinfo)
    return table


def _headers() -> dict[str, str]:
    return {FEED_AUTH_HEADER: SECRET}


# ---------------------------------------------------------------- auth


@pytest.mark.parametrize("path", ENDPOINTS)
async def test_every_utility_feed_requires_the_shared_secret(
    client: httpx.AsyncClient, upstream: Upstream, path: str
) -> None:
    assert (await client.get(path)).status_code == 404
    assert (await client.get(path, headers={FEED_AUTH_HEADER: "wrong"})).status_code == 404
    assert upstream.requests == []


# ---------------------------------------------------------------- url-to-markdown


def _serve_page(upstream: Upstream, body: str | bytes = PAGE, headers: dict[str, str] | None = None) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers=headers or HTML_HEADERS)

    upstream.handler = handle


async def test_url_to_markdown_converts_and_extracts_metadata(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _serve_page(upstream)
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200, response.text
    data = response.json()
    md = data["markdown"]
    assert data["title"] == "Example Page"
    assert data["description"] == "A sample page"
    assert data["canonical"] == "https://public.example/canonical"
    assert data["final_url"] == "https://public.example/"
    assert data["truncated"] is False
    assert "# Welcome" in md
    assert "## Items" in md
    assert "[about us](https://public.example/about)" in md
    assert "- alpha\n- beta" in md
    assert "1. first\n2. second" in md
    assert "> Quoted text" in md
    code = chr(96)
    assert code + "inline()" + code in md
    assert code * 3 + '\nprint("hi")\n' + code * 3 in md
    for noise in ("Nav link", "svg noise", "noscript noise", "alert(1)", "Footer noise", "color:red"):
        assert noise not in md


async def test_url_to_markdown_caps_output_at_50kb(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _serve_page(
        upstream,
        "<html><body>" + "".join(f"<p>paragraph number {i} with some text</p>" for i in range(4000)) + "</body></html>",
    )
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200
    data = response.json()
    assert data["truncated"] is True
    assert len(data["markdown"].encode("utf-8")) <= 50 * 1024


async def test_url_to_markdown_rejects_bodies_over_2mib(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _serve_page(upstream, b"<html><body>" + b"a" * (2 * 1024 * 1024 + 10) + b"</body></html>")
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://169.254.1.1/",
        "http://100.64.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://0.0.0.0/",
        "http://[fe80::1]/",
        "http://[fd00::1]/",
        "http://224.0.0.1/",
        "file:///etc/passwd",
        "ftp://public.example/",
        "javascript:alert(1)",
        "https:///nohost",
        "https://user:pw@public.example/",
        "http://intranet/",
        "http://service.internal/",
        "http://printer.local/",
    ],
)
async def test_url_to_markdown_blocks_non_public_targets(
    client: httpx.AsyncClient, upstream: Upstream, url: str
) -> None:
    _serve_page(upstream)
    response = await client.get("/internal/feeds/url-to-markdown", params={"url": url}, headers=_headers())
    assert response.status_code in (400, 422), response.text
    assert upstream.requests == []


async def test_url_to_markdown_blocks_hostnames_resolving_to_private_addresses(
    client: httpx.AsyncClient, upstream: Upstream, fake_dns: dict[str, list[str]]
) -> None:
    fake_dns["rebind.example"] = ["93.184.216.34", "10.1.2.3"]
    fake_dns["cgnat.example"] = ["100.64.0.1"]
    _serve_page(upstream)
    for host in ("rebind.example", "cgnat.example"):
        response = await client.get(
            "/internal/feeds/url-to-markdown", params={"url": f"https://{host}/"}, headers=_headers()
        )
        assert response.status_code == 422
    assert upstream.requests == []


@pytest.mark.parametrize(
    "location",
    ["http://169.254.169.254/latest/", "http://127.0.0.1/admin", "http://10.0.0.1/", "file:///etc/passwd"],
)
async def test_url_to_markdown_blocks_redirects_to_private_targets(
    client: httpx.AsyncClient, upstream: Upstream, location: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, content=PAGE, headers=HTML_HEADERS)

    upstream.handler = handle
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 422, response.text
    assert len(upstream.requests) == 1


async def test_url_to_markdown_follows_public_relative_redirects(client: httpx.AsyncClient, upstream: Upstream) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/moved"})
        return httpx.Response(200, content=PAGE, headers=HTML_HEADERS)

    upstream.handler = handle
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200
    assert response.json()["final_url"] == "https://public.example/moved"


async def test_url_to_markdown_allows_three_redirects_and_rejects_four(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    def make(limit: int) -> Any:
        def handle(request: httpx.Request) -> httpx.Response:
            step = int(request.url.path.strip("/") or "0")
            if step < limit:
                return httpx.Response(302, headers={"location": f"/{step + 1}"})
            return httpx.Response(200, content=PAGE, headers=HTML_HEADERS)

        return handle

    upstream.handler = make(3)
    ok = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/0"}, headers=_headers()
    )
    assert ok.status_code == 200, ok.text
    upstream.requests.clear()
    upstream.handler = make(4)
    too_many = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/0"}, headers=_headers()
    )
    assert too_many.status_code == 422
    assert len(upstream.requests) == 4


async def test_url_to_markdown_maps_upstream_failures(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: httpx.Response(500, content=b"boom")
    assert (
        await client.get(
            "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
        )
    ).status_code == 502

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.handler = timeout
    assert (
        await client.get(
            "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
        )
    ).status_code == 504


# ---------------------------------------------------------------- crypto-prices

CG_IDS = {"kaspa": 0.05, "bitcoin": 90000.0, "ethereum": 3000.0, "solana": 150.0, "usd-coin": 1.0, "tether": 1.0}


def _crypto_handler(
    upstream: Upstream, *, coingecko: bool = True, cg_ids: dict[str, float] | None = None, binance: bool = True
) -> None:
    ids = CG_IDS if cg_ids is None else cg_ids

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.coingecko.com":
            if not coingecko:
                return httpx.Response(429)
            asked = request.url.params["ids"].split(",")
            return httpx.Response(200, json={i: {"usd": ids[i], "usd_24h_change": 1.5} for i in asked if i in ids})
        if request.url.host == "api.binance.com":
            if not binance:
                return httpx.Response(500)
            return httpx.Response(200, json={"lastPrice": "2.5", "priceChangePercent": "-0.7"})
        return httpx.Response(404)

    upstream.handler = handle


async def test_crypto_prices_default_basket_from_coingecko(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _crypto_handler(upstream)
    response = await client.get("/internal/feeds/crypto-prices", headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert [p["symbol"] for p in data["prices"]] == ["KAS", "BTC", "ETH", "SOL", "USDC", "USDT"]
    assert all(p["source"] == "coingecko" for p in data["prices"])
    assert data["prices"][1]["usd"] == 90000.0
    assert data["unavailable"] == []


async def test_crypto_prices_normalizes_and_dedups_and_falls_back_to_binance(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    _crypto_handler(upstream)
    response = await client.get(
        "/internal/feeds/crypto-prices", params={"symbols": " btc, KAS ,btc, kas, xyzq "}, headers=_headers()
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert [(p["symbol"], p["source"]) for p in data["prices"]] == [
        ("BTC", "coingecko"),
        ("KAS", "coingecko"),
        ("XYZQ", "binance"),
    ]
    binance = [r for r in upstream.requests if r.url.host == "api.binance.com"]
    assert [r.url.params["symbol"] for r in binance] == ["XYZQUSDT"]


async def test_crypto_prices_binance_fallback_when_coingecko_fails(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    _crypto_handler(upstream, coingecko=False)
    response = await client.get("/internal/feeds/crypto-prices", params={"symbols": "BTC,ETH"}, headers=_headers())
    assert response.status_code == 200
    assert [p["source"] for p in response.json()["prices"]] == ["binance", "binance"]
    _crypto_handler(upstream, coingecko=False, binance=False)
    failed = await client.get("/internal/feeds/crypto-prices", params={"symbols": "SOL"}, headers=_headers())
    assert failed.status_code == 503


@pytest.mark.parametrize(
    "symbols", ["A", "BTC,$ETH", "TOOLONGSYMBOL", "BTC,ETH!", ",".join(f"S{i:02d}" for i in range(21))]
)
async def test_crypto_prices_rejects_invalid_symbols(
    client: httpx.AsyncClient, upstream: Upstream, symbols: str
) -> None:
    _crypto_handler(upstream)
    response = await client.get("/internal/feeds/crypto-prices", params={"symbols": symbols}, headers=_headers())
    assert response.status_code == 422
    assert upstream.requests == []


async def test_crypto_prices_are_cached_for_30s(client: httpx.AsyncClient, upstream: Upstream, redis: Any) -> None:
    _crypto_handler(upstream)
    first = await client.get("/internal/feeds/crypto-prices", params={"symbols": "BTC,KAS"}, headers=_headers())
    calls = len(upstream.requests)
    second = await client.get("/internal/feeds/crypto-prices", params={"symbols": "kas, btc"}, headers=_headers())
    assert first.json() == second.json()
    assert len(upstream.requests) == calls
    ttl = await redis.ttl("kasgate:feed:crypto-prices:v1:BTC,KAS")
    assert 0 < ttl <= 30


# ---------------------------------------------------------------- kaspa-tx

TXID = "AB" * 32
ADDR = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e"


def _tx_body(accepted: bool = True) -> dict[str, Any]:
    return {
        "transaction_id": TXID.lower(),
        "is_accepted": accepted,
        "block_time": 1796178935510,
        "accepting_block_hash": "cc" * 32 if accepted else None,
        "accepting_block_blue_score": 123456 if accepted else None,
        "mass": "2036",
        "inputs": [{"previous_outpoint_hash": "dd" * 32}],
        "outputs": [
            {"amount": 150000000, "script_public_key_address": ADDR},
            {"amount": "50000000", "script_public_key_address": ADDR},
        ],
    }


async def test_kaspa_tx_accepted_summary_and_15s_cache(
    client: httpx.AsyncClient, upstream: Upstream, redis: Any
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api-tn10.kaspa.org"
        assert request.url.path == f"/transactions/{TXID.lower()}"
        assert request.url.params["resolve_previous_outpoints"] == "light"
        return httpx.Response(200, json=_tx_body())

    upstream.handler = handle
    response = await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID}, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["txid"] == TXID.lower()
    assert data["network"] == "kaspa:testnet-10"
    assert data["is_accepted"] is True
    assert data["accepting_block_blue_score"] == 123456
    assert data["mass"] == 2036
    assert data["inputs_count"] == 1 and data["outputs_count"] == 2
    assert data["total_output_sompi"] == 200000000
    assert data["total_output_kas"] == "2"
    assert data["outputs"][0] == {"address": ADDR, "amount_sompi": 150000000, "amount_kas": "1.5"}
    assert 0 < await redis.ttl(f"kasgate:feed:kaspa-tx:v1:kaspa:testnet-10:{TXID.lower()}") <= 15
    await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID.lower()}, headers=_headers())
    assert len(upstream.requests) == 1


async def test_kaspa_tx_unaccepted_uses_5s_cache(client: httpx.AsyncClient, upstream: Upstream, redis: Any) -> None:
    upstream.handler = lambda request: httpx.Response(200, json=_tx_body(accepted=False))
    response = await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID}, headers=_headers())
    assert response.status_code == 200
    assert response.json()["is_accepted"] is False
    assert response.json()["accepting_block_hash"] is None
    assert 0 < await redis.ttl(f"kasgate:feed:kaspa-tx:v1:kaspa:testnet-10:{TXID.lower()}") <= 5


@pytest.mark.parametrize("txid", ["abc", "zz" * 32, "ab" * 31, "ab" * 33, "0x" + "ab" * 31])
async def test_kaspa_tx_rejects_invalid_txid(client: httpx.AsyncClient, upstream: Upstream, txid: str) -> None:
    assert (await client.get("/internal/feeds/kaspa-tx", params={"txid": txid}, headers=_headers())).status_code == 422
    assert upstream.requests == []


async def test_kaspa_tx_upstream_errors(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: httpx.Response(404, json={"detail": "not found"})
    assert (await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID}, headers=_headers())).status_code == 404
    upstream.handler = lambda request: httpx.Response(500)
    assert (await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID}, headers=_headers())).status_code == 502

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    upstream.handler = down
    assert (await client.get("/internal/feeds/kaspa-tx", params={"txid": TXID}, headers=_headers())).status_code == 502


# ---------------------------------------------------------------- dns-whois

DOH = {
    "A": {"Status": 0, "Answer": [{"name": "example.com", "type": 1, "data": "93.184.216.34"}]},
    "AAAA": {
        "Status": 0,
        "Answer": [{"name": "example.com", "type": 28, "data": "2606:2800:220:1:248:1893:25c8:1946"}],
    },
    "MX": {"Status": 0, "Answer": [{"name": "example.com", "type": 15, "data": "10 mail.example.com."}]},
    "TXT": {"Status": 0, "Answer": [{"name": "example.com", "type": 16, "data": '"v=spf1 -all"'}]},
    "NS": {
        "Status": 0,
        "Answer": [
            {"name": "example.com", "type": 2, "data": "a.iana-servers.net."},
            {"name": "example.com", "type": 2, "data": "b.iana-servers.net."},
        ],
    },
}
RDAP = {
    "status": ["client transfer prohibited"],
    "events": [
        {"eventAction": "registration", "eventDate": "1995-08-14T04:00:00Z"},
        {"eventAction": "last changed", "eventDate": "2024-08-14T07:01:44Z"},
        {"eventAction": "expiration", "eventDate": "2025-08-13T04:00:00Z"},
    ],
    "entities": [
        {
            "roles": ["registrar"],
            "vcardArray": [
                "vcard",
                [["version", {}, "text", "4.0"], ["fn", {}, "text", "RESERVED-Internet Assigned Numbers Authority"]],
            ],
        }
    ],
    "nameservers": [{"ldhName": "A.IANA-SERVERS.NET"}, {"ldhName": "B.IANA-SERVERS.NET"}],
}


def _dns_handler(upstream: Upstream, *, cloudflare: bool = True, rdap: str = "ok") -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "cloudflare-dns.com":
            assert request.headers["accept"] == "application/dns-json"
            if not cloudflare:
                return httpx.Response(503)
            return httpx.Response(200, json=DOH[request.url.params["type"]])
        if host == "dns.google":
            return httpx.Response(200, json=DOH[request.url.params["type"]])
        if host == "rdap.org":
            if rdap == "redirect":
                return httpx.Response(302, headers={"location": "https://rdap.verisign.example/domain/example.com"})
            if rdap == "ok":
                return httpx.Response(200, json=RDAP)
            return httpx.Response(404)
        if host == "rdap.verisign.example":
            return httpx.Response(200, json=RDAP)
        return httpx.Response(404)

    upstream.handler = handle


async def test_dns_whois_returns_records_and_rdap(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _dns_handler(upstream, rdap="redirect")
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "Example.COM."}, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["domain"] == "example.com"
    assert data["dns"] == {
        "a": ["93.184.216.34"],
        "aaaa": ["2606:2800:220:1:248:1893:25c8:1946"],
        "mx": ["10 mail.example.com."],
        "txt": ['"v=spf1 -all"'],
        "ns": ["a.iana-servers.net.", "b.iana-servers.net."],
    }
    assert data["rdap"] == {
        "registrar": "RESERVED-Internet Assigned Numbers Authority",
        "status": ["client transfer prohibited"],
        "created": "1995-08-14T04:00:00Z",
        "updated": "2024-08-14T07:01:44Z",
        "expires": "2025-08-13T04:00:00Z",
        "nameservers": ["a.iana-servers.net", "b.iana-servers.net"],
    }


async def test_dns_whois_falls_back_to_google_and_tolerates_missing_rdap(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    _dns_handler(upstream, cloudflare=False, rdap="404")
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["dns"]["a"] == ["93.184.216.34"]
    assert data["rdap"] is None
    assert any(r.url.host == "dns.google" for r in upstream.requests)


@pytest.mark.parametrize(
    "domain",
    [
        "localhost",
        "127.0.0.1",
        "1.2.3.4",
        "::1",
        "http://example.com",
        "example.com/path",
        "example.com:443",
        "exa mple.com",
        "-bad.com",
        "bad-.com",
        "a" * 64 + ".com",
        "a." * 130 + "com",
        "",
    ],
)
async def test_dns_whois_rejects_invalid_domains(client: httpx.AsyncClient, upstream: Upstream, domain: str) -> None:
    _dns_handler(upstream)
    response = await client.get("/internal/feeds/dns-whois", params={"domain": domain}, headers=_headers())
    assert response.status_code == 422, response.text
    assert upstream.requests == []


async def test_dns_whois_cached_for_60s(client: httpx.AsyncClient, upstream: Upstream, redis: Any) -> None:
    _dns_handler(upstream)
    first = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    calls = len(upstream.requests)
    second = await client.get("/internal/feeds/dns-whois", params={"domain": "EXAMPLE.com"}, headers=_headers())
    assert first.json() == second.json()
    assert len(upstream.requests) == calls
    assert 0 < await redis.ttl("kasgate:feed:dns-whois:v1:example.com") <= 60


# ---------------------------------------------------------------- weather

GEO = {
    "results": [
        {
            "name": "Hanoi",
            "country": "Vietnam",
            "admin1": "Hanoi",
            "latitude": 21.0245,
            "longitude": 105.8412,
            "timezone": "Asia/Bangkok",
        }
    ]
}
FORECAST = {
    "timezone": "Asia/Bangkok",
    "current": {
        "time": "2026-12-22T14:00",
        "temperature_2m": 22.4,
        "relative_humidity_2m": 70,
        "apparent_temperature": 22.0,
        "is_day": 1,
        "weather_code": 2,
        "wind_speed_10m": 8.3,
    },
    "daily": {
        "time": [f"2026-12-{d}" for d in range(22, 29)],
        "weather_code": [2, 3, 61, 0, 1, 95, 80],
        "temperature_2m_max": [24.0] * 7,
        "temperature_2m_min": [17.0] * 7,
        "precipitation_sum": [0.0, 0.1, 5.2, 0.0, 0.0, 12.0, 3.0],
        "precipitation_probability_max": [10, 20, 80, 0, 5, 90, 60],
        "wind_speed_10m_max": [12.0] * 7,
    },
}


def _weather_handler(upstream: Upstream, *, found: bool = True) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "geocoding-api.open-meteo.com":
            return httpx.Response(200, json=GEO if found else {"generationtime_ms": 0.5})
        if request.url.host == "api.open-meteo.com":
            return httpx.Response(200, json=FORECAST)
        return httpx.Response(404)

    upstream.handler = handle


async def test_weather_by_city(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _weather_handler(upstream)
    response = await client.get("/internal/feeds/weather", params={"city": "Hanoi"}, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["location"] == {
        "name": "Hanoi",
        "country": "Vietnam",
        "admin1": "Hanoi",
        "latitude": 21.0245,
        "longitude": 105.8412,
        "timezone": "Asia/Bangkok",
    }
    assert data["current"]["temperature_c"] == 22.4
    assert data["current"]["weather_description"] == "Partly cloudy"
    assert data["current"]["is_day"] is True
    assert len(data["daily"]) == 7
    assert data["daily"][2]["weather_description"] == "Slight rain"
    assert data["daily"][2]["precipitation_probability_pct"] == 80


async def test_weather_by_coordinates_and_cache(client: httpx.AsyncClient, upstream: Upstream, redis: Any) -> None:
    _weather_handler(upstream)
    first = await client.get("/internal/feeds/weather", params={"lat": "21.02", "lon": "105.84"}, headers=_headers())
    assert first.status_code == 200, first.text
    assert first.json()["location"]["name"] is None
    assert not any(r.url.host == "geocoding-api.open-meteo.com" for r in upstream.requests)
    calls = len(upstream.requests)
    second = await client.get("/internal/feeds/weather", params={"lat": "21.02", "lon": "105.84"}, headers=_headers())
    assert first.json() == second.json()
    assert len(upstream.requests) == calls
    keys = [k async for k in redis.scan_iter("kasgate:feed:weather:v1:*")]
    assert len(keys) == 1
    assert 0 < await redis.ttl(keys[0]) <= 300


async def test_weather_city_not_found(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _weather_handler(upstream, found=False)
    response = await client.get("/internal/feeds/weather", params={"city": "zzzzqqq"}, headers=_headers())
    assert response.status_code == 404


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"lat": "21"},
        {"lon": "105"},
        {"lat": "91", "lon": "0"},
        {"lat": "0", "lon": "181"},
        {"lat": "abc", "lon": "0"},
        {"city": "   "},
        {"city": "Hanoi", "lat": "21", "lon": "105"},
        {"city": "x" * 101},
    ],
)
async def test_weather_rejects_invalid_queries(
    client: httpx.AsyncClient, upstream: Upstream, params: dict[str, str]
) -> None:
    _weather_handler(upstream)
    response = await client.get("/internal/feeds/weather", params=params, headers=_headers())
    assert response.status_code == 422, response.text
    assert upstream.requests == []


# ---------------------------------------------------------------- review regressions


async def test_url_to_markdown_handles_adversarial_deep_html_quickly(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    import time
    import tracemalloc

    deep_lists = "<ul><li>" * 3000 + "deep" + "</li></ul>" * 3000
    deep_quotes = "<blockquote>" * 3000 + "quoted" + "</blockquote>" * 3000
    many_blocks = "<div>" * 20000 + "<p>x</p>" * 20000
    body = "<html><body>" + deep_lists + deep_quotes + many_blocks + "<p>" + "word " * 300000 + "</p></body></html>"
    _serve_page(upstream, body)
    tracemalloc.start()
    started = time.monotonic()
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    elapsed = time.monotonic() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["truncated"] is True
    assert len(data["markdown"].encode("utf-8")) <= 50 * 1024
    assert elapsed < 5.0, elapsed
    assert peak < 64 * 1024 * 1024, peak


def test_markdown_converter_caps_nesting_and_buffer() -> None:
    from app.utility_feeds import MAX_NESTING_DEPTH, _HtmlToMarkdown

    parser = _HtmlToMarkdown("https://public.example/")
    parser.feed("<ul>" * 40 + "<li>item</li>" + "</ul>" * 40 + "<blockquote>" * 40 + "q" + "</blockquote>" * 40)
    parser.close()
    md = parser.markdown()
    indents = [len(line) - len(line.lstrip(" ")) for line in md.splitlines() if "item" in line]
    assert indents and max(indents) <= 2 * (MAX_NESTING_DEPTH - 1)
    quote_lines = [line for line in md.splitlines() if line.startswith(">")]
    assert quote_lines and max(line.count(">") for line in quote_lines) <= MAX_NESTING_DEPTH

    small = _HtmlToMarkdown("https://public.example/", buffer_limit=1024)
    small.feed("<p>" + "abcdefgh " * 5000 + "</p>")
    small.close()
    assert small.truncated is True
    assert len(small.markdown().encode("utf-8")) <= 1024 + 8


@pytest.mark.parametrize("location", ["http://[::1", "http://[bad/", "//[::1/x"])
async def test_url_to_markdown_malformed_redirect_location_is_not_500(
    client: httpx.AsyncClient, upstream: Upstream, location: str
) -> None:
    upstream.handler = lambda request: httpx.Response(302, headers={"location": location})
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code in (400, 422, 502), response.text


@pytest.mark.parametrize("url", ["http://[::1", "https://[::1", "http://[bad.example/"])
async def test_url_to_markdown_malformed_input_url_is_not_500(
    client: httpx.AsyncClient, upstream: Upstream, url: str
) -> None:
    _serve_page(upstream)
    response = await client.get("/internal/feeds/url-to-markdown", params={"url": url}, headers=_headers())
    assert response.status_code in (400, 422, 502), response.text


async def test_url_to_markdown_ignores_malformed_hrefs(client: httpx.AsyncClient, upstream: Upstream) -> None:
    html = (
        '<html><head><link rel="canonical" href="http://[::1"></head><body>'
        '<p><a href="http://[::1">broken</a> and <a href="/ok">fine</a></p>'
        '<p><a href="https://[bad/">also broken</a></p></body></html>'
    )
    _serve_page(upstream, html)
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["canonical"] is None
    assert "broken" in data["markdown"]
    assert "[broken](" not in data["markdown"]
    assert "[fine](https://public.example/ok)" in data["markdown"]


async def test_url_to_markdown_requests_identity_encoding(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _serve_page(upstream)
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200
    assert upstream.requests[0].headers["accept-encoding"] == "identity"


async def test_url_to_markdown_rejects_encoded_bodies(client: httpx.AsyncClient, upstream: Upstream) -> None:
    import gzip

    _serve_page(upstream, gzip.compress(PAGE.encode()), {**HTML_HEADERS, "content-encoding": "gzip"})
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 502


@pytest.mark.parametrize("href", ["javascript:alert(1)", "data:text/html,hi", "file:///etc/passwd"])
async def test_url_to_markdown_canonical_ignores_non_http_schemes(
    client: httpx.AsyncClient, upstream: Upstream, href: str
) -> None:
    _serve_page(upstream, f'<html><head><link rel="canonical" href="{href}"></head><body><p>x</p></body></html>')
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.status_code == 200, response.text
    assert response.json()["canonical"] is None


async def test_url_to_markdown_canonical_keeps_https(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _serve_page(
        upstream,
        '<html><head><link rel="canonical" href="https://public.example/c"></head><body><p>x</p></body></html>',
    )
    response = await client.get(
        "/internal/feeds/url-to-markdown", params={"url": "https://public.example/"}, headers=_headers()
    )
    assert response.json()["canonical"] == "https://public.example/c"


async def test_rdap_requests_identity_encoding(client: httpx.AsyncClient, upstream: Upstream) -> None:
    _dns_handler(upstream)
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200
    rdap = [r for r in upstream.requests if r.url.host == "rdap.org"]
    assert rdap and all(r.headers["accept-encoding"] == "identity" for r in rdap)
    assert response.json()["rdap"] is not None


async def test_rdap_oversized_body_degrades_to_null(client: httpx.AsyncClient, upstream: Upstream) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.org":
            return httpx.Response(200, content=b'{"pad": "' + b"a" * (1024 * 1024 + 10) + b'"}')
        return httpx.Response(200, json=DOH[request.url.params["type"]])

    upstream.handler = handle
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json()["rdap"] is None
    assert response.json()["dns"]["a"] == ["93.184.216.34"]


async def test_rdap_encoded_body_degrades_to_null(client: httpx.AsyncClient, upstream: Upstream) -> None:
    import gzip

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.org":
            return httpx.Response(
                200,
                content=gzip.compress(__import__("json").dumps(RDAP).encode()),
                headers={"content-encoding": "gzip"},
            )
        return httpx.Response(200, json=DOH[request.url.params["type"]])

    upstream.handler = handle
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200
    assert response.json()["rdap"] is None


@pytest.mark.parametrize(
    "location",
    [
        "http://rdap.example.org/domain/example.com",
        "https://127.0.0.1/domain/example.com",
        "https://169.254.169.254/",
        "https://10.0.0.1/",
        "https://[::1]/",
        "https://[::1",
        "file:///etc/passwd",
    ],
)
async def test_rdap_redirect_to_unsafe_target_degrades_to_null(
    client: httpx.AsyncClient, upstream: Upstream, location: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.org":
            return httpx.Response(302, headers={"location": location})
        if request.url.host in {"cloudflare-dns.com"}:
            return httpx.Response(200, json=DOH[request.url.params["type"]])
        return httpx.Response(200, json=RDAP)

    upstream.handler = handle
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json()["rdap"] is None
    assert all(r.url.host in {"rdap.org", "cloudflare-dns.com"} for r in upstream.requests)


async def test_rdap_redirect_to_hostname_resolving_privately_degrades_to_null(
    client: httpx.AsyncClient, upstream: Upstream, fake_dns: dict[str, list[str]]
) -> None:
    fake_dns["internal-rdap.example"] = ["192.168.0.10"]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.org":
            return httpx.Response(302, headers={"location": "https://internal-rdap.example/domain/example.com"})
        if request.url.host == "cloudflare-dns.com":
            return httpx.Response(200, json=DOH[request.url.params["type"]])
        return httpx.Response(200, json=RDAP)

    upstream.handler = handle
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200
    assert response.json()["rdap"] is None
    assert not any(r.url.host == "internal-rdap.example" for r in upstream.requests)


async def test_rdap_invalid_url_degrades_to_null(client: httpx.AsyncClient, upstream: Upstream) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.org":
            raise httpx.InvalidURL("bad url")
        return httpx.Response(200, json=DOH[request.url.params["type"]])

    upstream.handler = handle
    response = await client.get("/internal/feeds/dns-whois", params={"domain": "example.com"}, headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json()["rdap"] is None


async def test_weather_timeout_returns_504(client: httpx.AsyncClient, upstream: Upstream) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.handler = handle
    response = await client.get("/internal/feeds/weather", params={"lat": "21", "lon": "105"}, headers=_headers())
    assert response.status_code == 504
