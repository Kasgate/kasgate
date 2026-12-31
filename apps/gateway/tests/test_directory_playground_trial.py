"""Public directory "Run Free Trial" playground: POST /v1/directory/{slug}/playground-trial."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import directory_playground
from app.config import get_settings
from app.kaspa_types import validate_kaspa_address
from app.main import app as gateway_app
from app.models import Endpoint
from tests.conftest import Upstream, seed_endpoint

UPSTREAM_SECRET = "Bearer upstream-secret-token"
PATH = "/v1/directory/{slug}/playground-trial"


async def seed(
    maker: async_sessionmaker[AsyncSession],
    slug: str = "demo-api",
    *,
    upstream_url: str = "https://api.upstream.test/v1",
    listed: bool = True,
    active: bool = True,
    trials: int = 3,
    methods: list[str] | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    seeded = await seed_endpoint(
        maker,
        slug=slug,
        upstream_url=upstream_url,
        active=active,
        free_trial_calls=trials,
        methods=methods or ["GET"],
        headers=headers,
    )
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.id == seeded.endpoint_id).values(is_public_listed=listed))
        await session.commit()


async def call(client: httpx.AsyncClient, slug: str = "demo-api", body: Any = None, **kw: Any) -> httpx.Response:
    if body is None:
        return await client.post(PATH.format(slug=slug), **kw)
    if isinstance(body, bytes | str):
        return await client.post(PATH.format(slug=slug), content=body, **kw)
    return await client.post(PATH.format(slug=slug), json=body, **kw)


def dump(response: httpx.Response) -> str:
    return response.text + json.dumps(dict(response.headers))


# ---------------------------------------------------------------- success


async def test_success_returns_parsed_json(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(200, json={"temp": 21}, headers={"X-Upstream-Secret": "leak"})
    response = await call(client, body={})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["slug"] == "demo-api"
    assert data["upstream_status"] == 200
    assert isinstance(data["latency_ms"], int) and data["latency_ms"] >= 0
    assert data["content_type"] == "application/json"
    assert data["body"] == {"temp": 21}
    assert data["truncated"] is False
    assert data["trial_mode"] == "playground"
    assert upstream.requests[-1].method == "GET"
    assert "leak" not in dump(response)


async def test_no_body_and_custom_query_forwarded(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    assert (await call(client)).status_code == 200
    assert upstream.requests[-1].url.query == b""
    response = await call(client, body={"query": {"city": "Hue", "q": "a b&c=d"}})
    assert response.status_code == 200
    params = dict(upstream.requests[-1].url.params)
    assert params == {"city": "Hue", "q": "a b&c=d"}
    assert upstream.requests[-1].url.host == "api.upstream.test"
    assert upstream.requests[-1].url.path == "/v1"


async def test_query_cannot_change_host_or_inject_crlf(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    response = await call(client, body={"query": {"x": "@evil.test/../../admin?host=evil.test#frag"}})
    assert response.status_code == 200
    assert upstream.requests[-1].url.host == "api.upstream.test"
    for bad in ({"x": "a\r\nb"}, {"x\n": "a"}, {"x": "a\x00"}, {"x": "\x7f"}):
        decoded = {k.encode().decode("unicode_escape"): v.encode().decode("unicode_escape") for k, v in bad.items()}
        assert (await call(client, body={"query": decoded})).status_code == 422


@pytest.mark.parametrize(
    "query",
    [
        {f"k{i}": "v" for i in range(11)},
        {"k": "v" * 201},
        {"k" * 65: "v"},
        {"": "v"},
        ["a"],
        "abc",
    ],
)
async def test_invalid_query_rejected(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], query: Any
) -> None:
    await seed(sessionmaker)
    response = await call(client, body={"query": query})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_query"


async def test_malformed_body_rejected(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed(sessionmaker)
    assert (await call(client, body=b"{not json")).status_code == 422
    assert (await call(client, body=b"[1]")).status_code == 422
    assert (await call(client, body={"other": 1})).status_code == 422
    assert (await call(client, body={"query": None})).status_code == 200


# ---------------------------------------------------------------- eligibility


@pytest.mark.parametrize(
    "kwargs",
    [{"listed": False}, {"active": False}, {"trials": 0}, {"methods": ["POST"]}],
)
async def test_ineligible_endpoints_are_404(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    kwargs: dict[str, Any],
) -> None:
    await seed(sessionmaker, **kwargs)
    response = await call(client, body={})
    assert response.status_code == 404
    assert upstream.requests == []


async def test_unknown_and_invalid_slug(client: httpx.AsyncClient) -> None:
    assert (await call(client, "no-such-endpoint", body={})).status_code == 404
    for bad in ("A", "Bad_Slug", "-abc", "a" * 80, "ab"):
        assert (await call(client, bad, body={})).status_code in (400, 404)
    assert (await call(client, "Bad_Slug", body={})).status_code == 400


async def test_circuit_broken_is_503(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.slug == "demo-api")
            .values(circuit_broken_until=datetime.now(UTC) + timedelta(hours=1))
        )
        await session.commit()
    response = await call(client, body={})
    assert response.status_code == 503
    assert response.json()["code"] == "endpoint_circuit_broken"
    assert upstream.requests == []


# ---------------------------------------------------------------- rate limits


def test_playground_rate_limit_defaults() -> None:
    fields = get_settings().__class__.model_fields
    assert fields["playground_trial_per_ip_per_window"].default == 20
    assert fields["playground_trial_per_ip_slug_per_window"].default == 3
    assert fields["playground_trial_window_seconds"].default == 600


async def test_per_ip_slug_limit(client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessionmaker)
    for _ in range(3):
        assert (await call(client, body={})).status_code == 200
    response = await call(client, body={})
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0


async def test_per_ip_limit(client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessionmaker, slug="demo-0")
    async with sessionmaker() as session:
        merchant_id = (
            await session.execute(select(Endpoint.merchant_id).where(Endpoint.slug == "demo-0"))
        ).scalar_one()
        for i in range(1, 8):
            session.add(
                Endpoint(
                    merchant_id=merchant_id,
                    slug=f"demo-{i}",
                    name="Demo",
                    upstream_url="https://api.upstream.test/v1",
                    is_public_listed=True,
                    allowed_methods=["GET"],
                    free_trial_calls=3,
                )
            )
        await session.commit()
    statuses = []
    for i in range(8):
        for _ in range(3):
            statuses.append((await call(client, f"demo-{i}", body={})).status_code)
    # 8 slugs x 3 calls stays within the 3 per (IP, slug) cap, so only the 20 per IP cap can trip.
    assert statuses[:20] == [200] * 20
    assert statuses[20] == 429


# ---------------------------------------------------------------- upstream failures and safety


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "localhost", "[::1]"])
async def test_private_upstream_blocked(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream, host: str
) -> None:
    await seed(sessionmaker, upstream_url=f"http://{host}:8080/secret-path")
    response = await call(client, body={})
    assert response.status_code == 502, response.text
    assert response.json()["code"] == "upstream_error"
    assert response.json()["detail"] == "Upstream request failed."
    assert isinstance(response.json()["latency_ms"], int)
    assert response.headers["cache-control"] == "no-store"
    assert upstream.requests == []
    text = dump(response)
    for leak in (host.strip("[]"), "secret-path", "Traceback", "ConnectError"):
        assert leak not in text


async def test_upstream_timeout(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out to https://api.upstream.test/v1", request=request)

    upstream.handler = handler
    response = await call(client, body={})
    assert response.status_code == 504
    assert response.json()["code"] == "upstream_timeout"
    assert isinstance(response.json()["latency_ms"], int)
    assert response.headers["cache-control"] == "no-store"
    assert "api.upstream.test" not in dump(response)


async def test_upstream_connect_error_and_5xx(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused at https://api.upstream.test/v1", request=request)

    upstream.handler = handler
    response = await call(client, body={})
    assert response.status_code == 502
    assert "api.upstream.test" not in dump(response)
    assert "ConnectError" not in dump(response)

    upstream.handler = lambda r: httpx.Response(503, text="internal failure at api.upstream.test")
    response = await call(client, body={})
    assert response.status_code == 502
    assert response.json() == {
        "detail": "Upstream request failed.",
        "code": "upstream_error",
        "latency_ms": response.json()["latency_ms"],
    }
    assert "internal failure" not in dump(response)


async def test_upstream_4xx_is_shown(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(404, json={"error": "missing"})
    response = await call(client, body={})
    assert response.status_code == 200
    assert response.json()["upstream_status"] == 404
    assert response.json()["body"] == {"error": "missing"}


async def test_redirect_not_followed(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})
    response = await call(client, body={})
    assert response.status_code == 200
    assert response.json()["upstream_status"] == 302
    assert len(upstream.requests) == 1
    assert "127.0.0.1" not in dump(response)


async def test_large_response_truncation(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(200, json={"data": "x" * 20000})
    data = (await call(client, body={})).json()
    assert data["truncated"] is True
    assert isinstance(data["body"], str) and len(data["body"].encode()) <= 16 * 1024

    upstream.handler = lambda r: httpx.Response(
        200, content=b"y" * (5 * 1024 * 1024), headers={"content-type": "text/plain"}
    )
    data = (await call(client, body={})).json()
    assert data["truncated"] is True
    assert len(data["body"].encode()) <= 16 * 1024


async def test_non_json_text_preview(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(200, text="<html>hi</html>", headers={"content-type": "text/html"})
    data = (await call(client, body={})).json()
    assert data["body"] == "<html>hi</html>"
    assert data["content_type"] == "text/html"
    assert data["truncated"] is False


async def test_no_secret_or_header_leakage(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker, headers={"Authorization": UPSTREAM_SECRET, "X-Api-Key": "merchant-key-123"})
    upstream.handler = lambda r: httpx.Response(
        200, json={"ok": True}, headers={"X-Internal-Token": "upstream-internal", "Set-Cookie": "s=1"}
    )
    response = await call(client, body={})
    assert response.status_code == 200
    sent = upstream.requests[-1].headers
    assert sent["authorization"] == UPSTREAM_SECRET
    text = dump(response)
    for leak in (UPSTREAM_SECRET, "merchant-key-123", "upstream-internal", "api.upstream.test", "set-cookie"):
        assert leak.lower() not in text.lower()


# ---------------------------------------------------------------- built-in feeds


async def test_builtin_feed_uses_demo_query_and_feed_secret(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings().public_base_url.rstrip("/")
    await seed(
        sessionmaker,
        slug="weather",
        upstream_url=f"{base}/internal/feeds/weather",
        headers={"X-KasGate-Feed-Secret": "feed-secret-value-123"},
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"city": "Hanoi"})

    from app import directory_playground

    def fake_client(port: int, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

    monkeypatch.setattr(directory_playground, "build_self_feed_client", fake_client)
    response = await call(client, "weather", body={})
    assert response.status_code == 200, response.text
    assert seen[0].url.host == "127.0.0.1"
    assert seen[0].url.params["city"] == "Hanoi"
    assert seen[0].headers["x-kasgate-feed-secret"] == "feed-secret-value-123"
    assert upstream.requests == []
    text = dump(response)
    assert "feed-secret-value-123" not in text
    assert "127.0.0.1" not in text
    assert "internal/feeds" not in text

    response = await call(client, "weather", body={"query": {"city": "Hue"}})
    assert response.status_code == 200
    assert seen[-1].url.params["city"] == "Hue"


async def test_merchant_slug_named_like_feed_gets_no_demo_query(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker, slug="weather", upstream_url="https://merchant.example.test/weather")
    assert (await call(client, "weather", body={})).status_code == 200
    assert upstream.requests[-1].url.query == b""


# ---------------------------------------------------------------- compressed responses (QA MEDIUM-1)


class _BombStream(httpx.AsyncByteStream):
    """Compressed wire body that records whether anyone read it."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.reads = 0

    async def __aiter__(self) -> Any:
        self.reads += 1
        yield self.payload


@pytest.mark.parametrize("encoding", ["gzip", "GZIP", " br ", "deflate", "gzip, identity"])
async def test_compressed_upstream_response_is_refused_without_reading(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    encoding: str,
) -> None:
    import gzip

    await seed(sessionmaker)
    bomb = gzip.compress(b"\0" * (32 * 1024 * 1024), compresslevel=9)
    assert len(bomb) < 64 * 1024
    stream = _BombStream(bomb)
    upstream.handler = lambda r: httpx.Response(
        200,
        headers={"content-type": "application/json", "content-encoding": encoding},
        stream=stream,
    )
    response = await call(client, body={})
    assert response.status_code == 502, response.text
    assert response.json()["code"] == "upstream_error"
    assert response.json()["detail"] == "Upstream request failed."
    assert isinstance(response.json()["latency_ms"], int)
    assert response.headers["cache-control"] == "no-store"
    assert stream.reads == 0


async def test_identity_content_encoding_is_accepted(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    upstream.handler = lambda r: httpx.Response(200, json={"ok": True}, headers={"content-encoding": "identity"})
    response = await call(client, body={})
    assert response.status_code == 200
    assert response.json()["body"] == {"ok": True}
    assert upstream.requests[-1].headers["accept-encoding"] == "identity"


# ---------------------------------------------------------------- network aware sample defaults

WEB_PUBLIC = Path(__file__).resolve().parents[2] / "web" / "public"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _settings_for(network: str) -> Any:
    return get_settings().model_copy(update={"kaspa_network": network})


def _feed_query_params() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    candidates: list[Any] = []
    for route in gateway_app.routes:
        original = getattr(route, "original_router", None)
        candidates.extend(original.routes if original is not None else [route])
    for route in candidates:
        if isinstance(route, APIRoute) and route.path.startswith("/internal/feeds/"):
            slug = route.path.removeprefix("/internal/feeds/")
            names = {field.alias for field in route.dependant.query_params}
            found[slug] = names
    return found


def test_defaults_are_network_aware() -> None:
    main = _settings_for("kaspa:mainnet")
    tn = _settings_for("kaspa:testnet-10")
    demo = directory_playground.demo_query_for
    assert demo("pdf-to-markdown", main) == {"url": "https://kasgate.app/sample.pdf"}
    assert demo("pdf-to-markdown", tn) == {"url": "https://testnet.kasgate.app/sample.pdf"}
    assert demo("rss-to-json", main) == {"url": "https://kasgate.app/feed.xml"}
    assert demo("rss-to-json", tn) == {"url": "https://testnet.kasgate.app/feed.xml"}
    main_address = "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5"
    tn_address = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
    assert demo("kaspa-address", main) == {"address": main_address}
    assert demo("kaspa-utxos", main)["address"] == main_address
    assert demo("kaspa-address", tn) == {"address": tn_address}
    assert demo("kaspa-utxos", tn)["address"] == tn_address
    main_tx = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"
    tn_tx = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"
    assert demo("kaspa-tx", main) == {"txid": main_tx}
    assert demo("kaspa-tx-decode", main) == {"tx_id": main_tx}
    assert demo("kaspa-tx", tn) == {"txid": tn_tx}
    assert demo("kaspa-tx-decode", tn) == {"tx_id": tn_tx}
    assert demo("kcc20-decode", tn) == {"tx_id": tn_tx}
    for slug in ("url-to-markdown", "url-screenshot", "web-metadata"):
        assert demo(slug, main) == {"url": "https://kasgate.app"}
        assert demo(slug, tn) == {"url": "https://testnet.kasgate.app"}
    for slug in ("dns-whois", "domain-security"):
        assert demo(slug, main) == {"domain": "kasgate.app"}
        assert demo(slug, tn) == {"domain": "testnet.kasgate.app"}


BUILTIN_SLUGS = [
    "weather",
    "dns-whois",
    "domain-security",
    "url-to-markdown",
    "url-screenshot",
    "pdf-to-markdown",
    "rss-to-json",
    "web-metadata",
    "kaspa-address",
    "kaspa-utxos",
    "kaspa-address-txs",
    "kaspa-address-tx-count",
    "kaspa-tx",
    "kaspa-tx-decode",
    "kcc20-decode",
]


async def test_defaults_have_no_example_com_and_valid_kaspa_inputs() -> None:
    for network, prefix in (("kaspa:mainnet", "kaspa:"), ("kaspa:testnet-10", "kaspatest:")):
        settings = _settings_for(network)
        routes = _feed_query_params()
        for slug in BUILTIN_SLUGS:
            query = directory_playground.demo_query_for(slug, settings)
            for key, value in query.items():
                assert "example.com" not in value, (slug, key, value)
                assert key in routes.get(slug, set()), (slug, key, routes.get(slug))
            if "address" in query:
                assert query["address"].startswith(prefix)
                assert validate_kaspa_address(query["address"], network) == query["address"]
            for key in ("txid", "tx_id"):
                if key in query:
                    txid = query[key]
                    assert HEX64.fullmatch(txid), txid
                    assert len(set(txid)) > 4, txid


def test_every_builtin_feed_route_is_audited() -> None:
    routes = _feed_query_params()
    assert routes, "no internal feed routes found"
    required = {slug for slug, names in routes.items() if names}
    # Every feed that declares query parameters must have defaults, except feeds whose parameters are all optional.
    optional_only = {"crypto-prices"}
    missing = required - set(BUILTIN_SLUGS) - optional_only
    assert not missing, missing


def test_sample_assets_parse() -> None:
    import io

    from pypdf import PdfReader

    from app.utility_pack import _parse_pdf_sync, parse_feed_xml

    pdf = (WEB_PUBLIC / "sample.pdf").read_bytes()
    assert pdf.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf[-16:]
    assert len(PdfReader(io.BytesIO(pdf), strict=True).pages) == 1
    page_count, _pages, _trunc, markdown, _tables, _meta = _parse_pdf_sync(pdf, max_pages=25)
    assert page_count == 1
    assert "KasGate Sample Document" in markdown
    feed = (WEB_PUBLIC / "feed.xml").read_bytes()
    parsed = parse_feed_xml(feed, url="https://kasgate.app/feed.xml", final_url="https://kasgate.app/feed.xml")
    assert parsed.feed_type == "rss"
    assert parsed.item_count >= 2


def test_gatekeeper_demo_path() -> None:
    assert directory_playground.demo_path_for("gatekeeper", "https://gw.kasgate.app/_gatekeeper/") == "l1/network"
    assert directory_playground.demo_path_for("gatekeeper", "https://gw.kasgate.app/_gatekeeper/l1/fees") == ""
    assert directory_playground.demo_path_for("weather", "https://gw.kasgate.app/_gatekeeper/") == ""


# ---------------------------------------------------------------- query coercion of primitive JSON values


async def test_primitive_query_values_are_coerced_to_strings(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await seed(sessionmaker)
    response = await call(
        client,
        body={
            "query": {
                "limit": 100,
                "min_confirmations": 10,
                "lat": 21.0285,
                "full_page": True,
                "include_sitemap": False,
                "negative": -3,
                "city": "Hue",
            }
        },
    )
    assert response.status_code == 200, response.text
    params = dict(upstream.requests[-1].url.params)
    assert params == {
        "limit": "100",
        "min_confirmations": "10",
        "lat": "21.0285",
        "full_page": "true",
        "include_sitemap": "false",
        "negative": "-3",
        "city": "Hue",
    }


def test_validate_query_coerces_primitives_directly() -> None:
    assert directory_playground.validate_query({"a": True, "b": False, "c": 7, "d": 1.5, "e": "x"}) == {
        "a": "true",
        "b": "false",
        "c": "7",
        "d": "1.5",
        "e": "x",
    }


@pytest.mark.parametrize(
    "raw",
    [
        b'{"query": {"k": null}}',
        b'{"query": {"lat": NaN}}',
        b'{"query": {"lat": Infinity}}',
        b'{"query": {"lat": -Infinity}}',
        b'{"query": {"lat": 1e999}}',
        b'{"query": {"k": {"nested": 1}}}',
        b'{"query": {"k": [1, 2]}}',
        b'{"query": {"k": ["a"]}}',
        b'{"query": {"k": "a\\u0001b"}}',
        json.dumps({"query": {f"k{i}": i for i in range(11)}}).encode(),
        json.dumps({"query": {"k": int("9" * 201)}}).encode(),
        json.dumps({"query": {"k": 10**200}}).encode(),
    ],
)
async def test_non_primitive_or_oversized_query_values_rejected(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream, raw: bytes
) -> None:
    await seed(sessionmaker)
    before = len(upstream.requests)
    response = await call(client, body=raw, headers={"content-type": "application/json"})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_query"
    assert len(upstream.requests) == before
