"""The gateway fetching its own /internal/feeds/* paid-feed upstreams over loopback, with no SSRF regression.

Only the gateway's configured public origin (scheme, host and port) followed by a clean /internal/feeds/<segments>
path is rewritten to http://127.0.0.1:<port>/internal/feeds/...; every other URL (including a direct loopback URL from
an untrusted endpoint) keeps going through the SSRF-guarded upstream client, which refuses loopback.
"""

import json
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from app import proxy
from app.models import Endpoint
from app.proxy import PreparedUpstream, RequestRejectedError, _call_upstream, _prepare_upstream, build_upstream_url
from app.security import (
    SelfFeedRejectedError,
    SelfFeedTransport,
    build_self_feed_client,
    build_upstream_client,
    encrypt_headers,
    is_self_feed_request_url,
    self_feed_target,
)
from tests.conftest import SettingsOverride, Upstream, paid_headers, seed_endpoint

OWN = "https://gw-kasgate.dagvault.io"
PORT = 8000
FEED_SECRET = "feed-secret-0123456789abcdef0123456789abcdef"
FEED_HEADER = "X-KasGate-Feed-Secret"
TX = "fe" * 32


def target(upstream_url: str, suffix: str = "", query: str = "") -> httpx.URL | None:
    built = build_upstream_url(upstream_url, suffix, query)
    return self_feed_target(upstream_url, built, public_base_url=OWN, port=PORT)


# ---------------------------------------------------------------- rewrite: accepted shapes


@pytest.mark.parametrize(
    ("upstream_url", "expected"),
    [
        (f"{OWN}/internal/feeds/kaspa-network", "http://127.0.0.1:8000/internal/feeds/kaspa-network"),
        (f"{OWN}/internal/feeds/kaspa-address", "http://127.0.0.1:8000/internal/feeds/kaspa-address"),
        (f"{OWN}/internal/feeds/kas-price", "http://127.0.0.1:8000/internal/feeds/kas-price"),
        (f"{OWN}:443/internal/feeds/kaspa-network", "http://127.0.0.1:8000/internal/feeds/kaspa-network"),
        (
            "https://GW-KASGATE.DAGVAULT.IO/internal/feeds/kaspa-network",
            "http://127.0.0.1:8000/internal/feeds/kaspa-network",
        ),
    ],
)
def test_own_origin_feed_urls_are_rewritten_to_loopback(upstream_url: str, expected: str) -> None:
    assert target(upstream_url) == httpx.URL(expected)


def test_query_string_is_preserved_and_only_the_path_comes_from_the_endpoint() -> None:
    rewritten = target(f"{OWN}/internal/feeds/kaspa-address?fixed=1", query="address=kaspatest%3Aqq&x=a%20b")
    assert rewritten == httpx.URL(
        "http://127.0.0.1:8000/internal/feeds/kaspa-address?fixed=1&address=kaspatest%3Aqq&x=a%20b"
    )


def test_a_clean_path_suffix_below_a_feed_base_is_allowed() -> None:
    assert target(f"{OWN}/internal/feeds", "kaspa-network") == httpx.URL(
        "http://127.0.0.1:8000/internal/feeds/kaspa-network"
    )
    assert target(f"{OWN}/internal/feeds/", "kaspa-network") == httpx.URL(
        "http://127.0.0.1:8000/internal/feeds/kaspa-network"
    )


def test_the_loopback_port_is_the_configured_one() -> None:
    built = build_upstream_url(f"{OWN}/internal/feeds/kaspa-network", "", "")
    rewritten = self_feed_target(f"{OWN}/internal/feeds/kaspa-network", built, public_base_url=OWN, port=9123)
    assert rewritten == httpx.URL("http://127.0.0.1:9123/internal/feeds/kaspa-network")


# ---------------------------------------------------------------- rewrite: everything else is NOT a self-feed


@pytest.mark.parametrize(
    "upstream_url",
    [
        "http://127.0.0.1:8000/internal/feeds/kaspa-network",  # direct loopback stays an SSRF target
        "http://localhost:8000/internal/feeds/kaspa-network",
        "http://[::1]:8000/internal/feeds/kaspa-network",
        f"{OWN}/v1/health",  # own origin, not a feed
        f"{OWN}/internal/other",
        f"{OWN}/internal/feedsx/kaspa-network",
        f"{OWN}/INTERNAL/FEEDS/kaspa-network",
        f"{OWN}/",
        "https://gw-kasgate.dagvault.io.evil.com/internal/feeds/kaspa-network",  # lookalike host
        "https://evil.gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
        "https://gw-kasgate.dagvault.io./internal/feeds/kaspa-network",  # trailing dot is a different name
        "https://gw-kasgate.dagvault.io@evil.com/internal/feeds/kaspa-network",  # userinfo: the host is evil.com
        "https://gw-kasgate.dagvault.io:pw@evil.com/internal/feeds/kaspa-network",
        "https://gw-kasgate.dagvault.io%40evil.com/internal/feeds/kaspa-network",
        "http://gw-kasgate.dagvault.io/internal/feeds/kaspa-network",  # wrong scheme
        "https://gw-kasgate.dagvault.io:8443/internal/feeds/kaspa-network",  # wrong port
        "https://gw-kasgate.dagvault.io:8000/internal/feeds/kaspa-network",
        "https://api.upstream.test/internal/feeds/kaspa-network",  # somebody else's /internal/feeds
    ],
)
def test_everything_but_the_own_origin_feed_is_left_to_the_ssrf_guarded_client(upstream_url: str) -> None:
    assert target(upstream_url) is None


@pytest.mark.parametrize(
    "upstream_url",
    [
        f"{OWN}/internal/feeds/../v1/health",
        f"{OWN}/internal/feeds/../admin",
        f"{OWN}/internal/feeds/%2e%2e/v1/health",
        f"{OWN}/internal/feeds/%2E%2E/v1/health",
        f"{OWN}/internal/feeds/.%2e/v1/health",
        f"{OWN}/internal/feeds/./kaspa-network",
        f"{OWN}/internal/feeds/kaspa-network/..",
        f"{OWN}/internal/feeds/kaspa%2fnetwork",
        f"{OWN}/internal/feeds/kaspa%5cnetwork",
        f"{OWN}/internal/feeds/%2e%2e%2fv1%2fhealth",
        f"{OWN}/internal/feeds//kaspa-network",
        f"{OWN}/internal/feeds/kaspa-network/",
        f"{OWN}/internal/feeds/kaspa network",
        f"{OWN}/internal/feeds/kaspa\\network",
        f"{OWN}/internal/feeds/a/b/c/d/e",
        "https://user@gw-kasgate.dagvault.io/internal/feeds/kaspa-network",  # userinfo ON the own origin
        "https://user:pw@gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
    ],
)
def test_an_own_origin_feed_url_that_is_not_clean_is_rejected(upstream_url: str) -> None:
    with pytest.raises(SelfFeedRejectedError):
        target(upstream_url)


@pytest.mark.parametrize("suffix", ["../v1/health", "kaspa-network/..", "a%2fb", "a b", "a/./b", "a\\b"])
def test_a_request_path_suffix_cannot_escape_or_dirty_the_feed_path(suffix: str) -> None:
    # Dot segments and backslashes are refused while the URL is built; the rest by the strict feed-path check.
    with pytest.raises((RequestRejectedError, SelfFeedRejectedError)):
        target(f"{OWN}/internal/feeds", suffix)


def test_a_suffix_that_leaves_the_feed_directory_is_never_rewritten() -> None:
    # The stored URL is not under /internal/feeds, so no suffix can turn it into a self-feed URL.
    assert target(f"{OWN}/v1", "internal/feeds/kaspa-network") is None


# ---------------------------------------------------------------- the loopback transport only reaches self-feeds


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("http://127.0.0.1:8000/internal/feeds/kaspa-network", True),
        ("http://127.0.0.1:8000/internal/feeds/kaspa-address?address=kaspatest%3Aqq", True),
        ("http://127.0.0.1:8000/v1/health", False),
        ("http://127.0.0.1:8000/internal/feeds/../v1/health", False),
        ("http://127.0.0.1:8000/internal/feeds/%2e%2e/health", False),
        ("http://127.0.0.1:8000/healthz", False),
        ("http://127.0.0.1:9999/internal/feeds/kaspa-network", False),
        ("https://127.0.0.1:8000/internal/feeds/kaspa-network", False),
        ("http://localhost:8000/internal/feeds/kaspa-network", False),
        ("http://127.0.0.2:8000/internal/feeds/kaspa-network", False),
        ("http://[::1]:8000/internal/feeds/kaspa-network", False),
        ("http://169.254.169.254/internal/feeds/kaspa-network", False),
        ("http://user@127.0.0.1:8000/internal/feeds/kaspa-network", False),
        ("https://gw-kasgate.dagvault.io/internal/feeds/kaspa-network", False),
    ],
)
def test_loopback_is_only_allowed_for_the_exact_self_feed_shape(url: str, allowed: bool) -> None:
    assert is_self_feed_request_url(httpx.URL(url), PORT) is allowed


async def test_self_feed_transport_refuses_everything_else_without_connecting() -> None:
    async with build_self_feed_client(PORT, 5.0) as client:
        for url in (
            "http://127.0.0.1:8000/v1/health",
            "http://127.0.0.1:8000/internal/feeds/../v1/health",
            "http://127.0.0.1:6379/internal/feeds/kaspa-network",
            "http://169.254.169.254/latest/meta-data/",
            "https://gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
        ):
            with pytest.raises(httpx.ConnectError):
                await client.get(url)


async def test_self_feed_transport_passes_a_clean_self_feed_and_never_follows_redirects() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/v1/health"})

    transport = SelfFeedTransport(PORT)
    transport._inner = httpx.MockTransport(handler)  # type: ignore[assignment]
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        response = await client.get("http://127.0.0.1:8000/internal/feeds/kaspa-network")
    assert response.status_code == 302 and len(seen) == 1  # the redirect is not followed
    follow = httpx.AsyncClient(transport=transport, follow_redirects=True)
    try:
        with pytest.raises(httpx.ConnectError):  # even if one were followed, the transport refuses the target
            await follow.get("http://127.0.0.1:8000/internal/feeds/kaspa-network")
    finally:
        await follow.aclose()


async def test_the_ssrf_guarded_upstream_client_still_refuses_loopback() -> None:
    async with build_upstream_client() as client:
        for url in (
            "http://127.0.0.1:8000/internal/feeds/kaspa-network",
            "http://localhost:8000/internal/feeds/kaspa-network",
            "http://[::1]:8000/internal/feeds/kaspa-network",
        ):
            with pytest.raises(httpx.ConnectError):
                await client.get(url)


# ---------------------------------------------------------------- the proxy wiring


def _request(query: bytes = b"") -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/p/feed",
        "raw_path": b"/p/feed",
        "query_string": query,
        "headers": [(b"host", b"gateway.test"), (b"cookie", b"a=1"), (b"x-trace", b"t")],
        "scheme": "http",
        "server": ("gateway.test", 80),
        "client": ("203.0.113.9", 4242),
    }
    return Request(scope, receive)


def _endpoint(upstream_url: str) -> Endpoint:
    return Endpoint(
        slug="feed", upstream_url=upstream_url, upstream_headers_encrypted=encrypt_headers({FEED_HEADER: FEED_SECRET})
    )


async def test_prepare_marks_only_the_own_origin_feed_as_self_feed(override_settings: SettingsOverride) -> None:
    override_settings(public_base_url=OWN)
    prepared = await _prepare_upstream(_request(b"address=x"), _endpoint(f"{OWN}/internal/feeds/kaspa-address"), "")
    assert prepared.self_feed is True
    assert prepared.url == httpx.URL("http://127.0.0.1:8000/internal/feeds/kaspa-address?address=x")
    sent = dict(prepared.headers)
    assert sent[FEED_HEADER] == FEED_SECRET
    assert "cookie" not in {name.lower() for name in sent}  # no client identity is forwarded
    assert sent["x-trace"] == "t"


@pytest.mark.parametrize(
    "upstream_url",
    [
        "http://127.0.0.1:8000/internal/feeds/kaspa-network",
        "https://gw-kasgate.dagvault.io.evil.com/internal/feeds/kaspa-network",
        "https://gw-kasgate.dagvault.io@evil.com/internal/feeds/kaspa-network",
    ],
)
async def test_prepare_never_marks_other_upstreams_as_self_feed(
    override_settings: SettingsOverride, upstream_url: str
) -> None:
    override_settings(public_base_url=OWN)
    prepared = await _prepare_upstream(_request(), _endpoint(upstream_url), "")
    assert prepared.self_feed is False
    assert prepared.url.host != "127.0.0.1" or str(prepared.url).startswith("http://127.0.0.1:8000/internal/feeds/")
    assert prepared.url == build_upstream_url(upstream_url, "", "")  # untouched: the guarded client decides


@pytest.mark.parametrize(
    "upstream_url",
    [
        "https://gw-kasgate.dagvault.io/v1/health",
        "http://gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
        "https://gw-kasgate.dagvault.io:8443/internal/feeds/kaspa-network",
    ],
)
async def test_prepare_refuses_own_origin_non_feed_upstreams(
    override_settings: SettingsOverride, upstream_url: str
) -> None:
    """N6: the gateway's own hostname is never an upstream, except the exact clean self-feed URL."""
    override_settings(public_base_url=OWN)
    with pytest.raises(RequestRejectedError) as raised:
        await _prepare_upstream(_request(), _endpoint(upstream_url), "")
    assert raised.value.status_code == 400


async def test_prepare_rejects_an_unclean_own_origin_feed_with_400(override_settings: SettingsOverride) -> None:
    override_settings(public_base_url=OWN)
    for upstream_url in (f"{OWN}/internal/feeds/../v1/health", f"{OWN}/internal/feeds/%2e%2e/v1/health"):
        with pytest.raises(RequestRejectedError) as raised:
            await _prepare_upstream(_request(), _endpoint(upstream_url), "")
        assert raised.value.status_code == 400
    with pytest.raises(RequestRejectedError):
        await _prepare_upstream(_request(), _endpoint(f"{OWN}/internal/feeds"), "..%2fv1")


async def test_a_forged_self_feed_flag_cannot_reach_loopback(
    override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_settings(public_base_url=OWN)

    def never(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        raise AssertionError("the loopback client must not be built for a non-feed URL")

    monkeypatch.setattr(proxy, "build_self_feed_client", never)
    forged = PreparedUpstream(url=httpx.URL("http://127.0.0.1:8000/v1/health"), headers=[], body=b"", self_feed=True)
    with pytest.raises(proxy.UpstreamFailedError):
        await _call_upstream(
            httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))), "GET", forged
        )


async def test_a_direct_loopback_url_goes_to_the_guarded_client_not_the_loopback_one(
    override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_settings(public_base_url=OWN)

    def never(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        raise AssertionError("the loopback client must not be used")

    monkeypatch.setattr(proxy, "build_self_feed_client", never)
    prepared = await _prepare_upstream(_request(), _endpoint("http://127.0.0.1:8000/internal/feeds/kaspa-network"), "")
    async with build_upstream_client() as guarded:
        with pytest.raises(proxy.UpstreamFailedError):
            await _call_upstream(guarded, "GET", prepared)


async def test_end_to_end_a_paid_call_to_an_own_origin_feed_is_served_over_loopback(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PUBLIC_BASE_URL is http://gateway.test in the suite.
    await seed_endpoint(
        sessionmaker,
        slug="feed",
        upstream_url="http://gateway.test/internal/feeds/kaspa-network",
        headers={FEED_HEADER: FEED_SECRET},
    )
    loopback = Upstream()
    loopback.handler = lambda request: httpx.Response(200, json={"network": "kaspa:testnet-10", "block_count": 1})
    built: list[tuple[int, float]] = []

    def fake_client(port: int, timeout_seconds: float) -> httpx.AsyncClient:
        built.append((port, timeout_seconds))
        return httpx.AsyncClient(transport=SelfFeedMock(loopback, port), follow_redirects=False)

    monkeypatch.setattr(proxy, "build_self_feed_client", fake_client)
    headers = await paid_headers(client, TX, "feed")
    response = await client.get(
        "/p/feed?x=1", headers={**headers, "Cookie": "tracking=1", "X-Forwarded-For": "203.0.113.9"}
    )
    assert response.status_code == 200
    assert response.json() == {"network": "kaspa:testnet-10", "block_count": 1}
    assert upstream.requests == []  # never through the public (hairpin) upstream client
    assert built and built[0][0] == 8000
    assert len(loopback.requests) == 1
    sent = loopback.requests[0]
    assert str(sent.url) == "http://127.0.0.1:8000/internal/feeds/kaspa-network?x=1"
    assert sent.headers[FEED_HEADER] == FEED_SECRET
    for leaked in ("cookie", "x-forwarded-for", "payment-signature", "x-payment"):
        assert leaked not in sent.headers


class SelfFeedMock(httpx.AsyncBaseTransport):
    """The real SelfFeedTransport guard in front of a recorded response, so the end-to-end test keeps the URL check."""

    def __init__(self, upstream: Upstream, port: int) -> None:
        self._guard = SelfFeedTransport(port)
        self._guard._inner = httpx.MockTransport(upstream)  # type: ignore[assignment]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._guard.handle_async_request(request)


async def test_an_own_origin_non_feed_path_still_uses_the_regular_upstream_client(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_endpoint(
        sessionmaker, slug="notfeed", upstream_url="http://gateway.test/v1/health", headers={FEED_HEADER: FEED_SECRET}
    )

    def never(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        raise AssertionError("the loopback client must not be used")

    monkeypatch.setattr(proxy, "build_self_feed_client", never)
    headers = await paid_headers(client, "fd" * 32, "notfeed")
    response = await client.get("/p/notfeed", headers=headers)
    # N6: an own-origin non-feed upstream is refused before any payment is taken or any upstream is called.
    assert response.status_code == 400
    assert upstream.requests == []


async def test_an_admin_flagged_own_origin_non_feed_path_uses_the_regular_upstream_client(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: SettingsOverride,
) -> None:
    seed = await seed_endpoint(
        sessionmaker, slug="notfeed", upstream_url="http://gateway.test/v1/health", headers={FEED_HEADER: FEED_SECRET}
    )
    override_settings(upstream_admin_merchant_ids=json.dumps([str(seed.merchant_id)]))

    def never(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        raise AssertionError("the loopback client must not be used")

    monkeypatch.setattr(proxy, "build_self_feed_client", never)
    headers = await paid_headers(client, "fd" * 32, "notfeed")
    response = await client.get("/p/notfeed", headers=headers)
    assert response.status_code == 200
    assert [str(r.url) for r in upstream.requests] == ["http://gateway.test/v1/health"]


def test_a_non_ascii_feed_path_is_rejected() -> None:
    built = httpx.URL(f"{OWN}/internal/feeds/kaspa-network")
    with pytest.raises(SelfFeedRejectedError):
        self_feed_target(f"{OWN}/internal/feeds/káspa-network", built, public_base_url=OWN, port=PORT)
