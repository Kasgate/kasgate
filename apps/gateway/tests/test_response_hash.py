"""X-KasGate-Response-Hash on fully buffered proxied 2xx /p/{slug} responses."""

import hashlib

import httpx
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse

from app.proxy import _attach_response_hash
from app.schemas import HEADER_RESPONSE_HASH
from tests.conftest import Seed, SettingsOverride, StubEngine, Upstream, paid_headers

BODY = b'{"hello":"kasgate"}'
DIGEST = hashlib.sha256(BODY).hexdigest()


def _tx(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


async def test_buffered_2xx_hash_matches_sha256_of_body(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, upstream: Upstream
) -> None:
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    headers = await paid_headers(client, _tx("2xx"))
    response = await client.get("/p/weather", headers=headers)
    assert response.status_code == 200
    assert response.content == BODY
    assert response.headers[HEADER_RESPONSE_HASH] == DIGEST
    assert hashlib.sha256(response.content).hexdigest() == DIGEST
    assert len(DIGEST) == 64 and DIGEST.lower() == DIGEST and DIGEST.isalnum()


async def test_hash_absent_on_402(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert HEADER_RESPONSE_HASH not in response.headers


async def test_hash_present_on_settled_non_2xx(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, upstream: Upstream
) -> None:
    for status in (418, 404, 500, 502):
        upstream.handler = lambda request, status=status: httpx.Response(status, content=BODY)
        headers = await paid_headers(client, _tx(f"non2xx-{status}"))
        response = await client.get("/p/weather", headers=headers)
        assert response.status_code == status
        assert response.content == BODY
        assert response.headers[HEADER_RESPONSE_HASH] == DIGEST


async def test_hash_absent_when_disabled(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(response_hash_enabled=False)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    headers = await paid_headers(client, _tx("disabled"))
    response = await client.get("/p/weather", headers=headers)
    assert response.status_code == 200
    assert response.content == BODY
    assert HEADER_RESPONSE_HASH not in response.headers


async def test_upstream_cannot_spoof_the_hash(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, upstream: Upstream
) -> None:
    spoof = "00" * 32
    upstream.handler = lambda request: httpx.Response(200, content=BODY, headers={HEADER_RESPONSE_HASH: spoof})
    headers = await paid_headers(client, _tx("spoof"))
    response = await client.get("/p/weather", headers=headers)
    assert response.status_code == 200
    assert response.headers[HEADER_RESPONSE_HASH] == DIGEST
    assert response.headers[HEADER_RESPONSE_HASH] != spoof


async def test_streamed_response_omits_the_hash(app: FastAPI) -> None:
    """The gateway has no /p/{slug} streaming path today; the helper must still omit a partial hash."""

    async def chunks() -> object:
        yield BODY

    streamed = StreamingResponse(chunks(), status_code=200)
    _attach_response_hash(streamed)
    assert HEADER_RESPONSE_HASH not in streamed.headers

    buffered = Response(content=BODY, status_code=200)
    _attach_response_hash(buffered)
    assert buffered.headers[HEADER_RESPONSE_HASH] == DIGEST

    error = Response(content=BODY, status_code=500)
    _attach_response_hash(error)
    assert HEADER_RESPONSE_HASH not in error.headers
