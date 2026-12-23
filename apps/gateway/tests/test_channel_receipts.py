"""KasRelay P3 b2: channel-paid kasgate-receipt-v1 issuance. Offline, fixture keypair only."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Endpoint
from app.receipts import (
    RECEIPT_TTL_SECONDS,
    ReceiptStreamingResponse,
    finalize_channel_response,
    receipt_lookup_id,
    receipt_redis_key,
    request_fingerprint,
    store_receipt,
)
from app.schemas import HEADER_PAYMENT_RESPONSE, HEADER_PREPAID_RECEIPT, HEADER_RECEIPT, HEADER_RESPONSE_HASH
from tests.conftest import OTHER_ADDRESS, PRICE_SOMPI, Seed, SettingsOverride, Upstream, paid_headers, seed_endpoint
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX
from tests.test_channel_gateway import (
    COVENANT,
    channel_row,
    insert_channel,
    set_endpoint_channels,
    voucher_header,
)
from tests.test_receipts import BODY, _b64, _request, _tx, _verify

PHASE1_RECEIPT_KEYS = frozenset(
    {
        "endpoint_slug",
        "gateway_signature",
        "key_id",
        "request_sha256",
        "response_sha256",
        "response_status",
        "scheme",
        "settled_at",
        "txid",
    }
)
CHANNEL_RECEIPT_KEYS = frozenset(
    {
        "channel_id",
        "endpoint_slug",
        "gateway_signature",
        "key_id",
        "payment_kind",
        "request_sha256",
        "response_sha256",
        "response_status",
        "scheme",
        "sequence",
        "settled_at",
        "settled_sompi",
    }
)
NODE_COVENANT = hashlib.sha256(b"covenant-kaspa-node").hexdigest()


@pytest_asyncio.fixture
async def channels_on(
    app: FastAPI,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
) -> None:
    override_settings(channels_enabled="true", receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    app.state.channel_lookup = object()
    await set_endpoint_channels(sessionmaker, seeded.slug, True)


def _stored_key(channel_id: str, sequence: int) -> str:
    return receipt_redis_key(f"channel:{channel_id}:{sequence}")


def _assert_channel_receipt(
    receipt: dict[str, Any],
    body: bytes,
    *,
    slug: str,
    sequence: int,
    settled_sompi: int,
    status: int,
    channel_id: str = COVENANT,
    expect_response_bytes: bool = False,
) -> None:
    expected_keys = CHANNEL_RECEIPT_KEYS | {"response_bytes"} if expect_response_bytes else CHANNEL_RECEIPT_KEYS
    assert set(receipt) == expected_keys
    if expect_response_bytes:
        assert receipt["response_bytes"] == len(body)
    assert "txid" not in receipt
    assert receipt["scheme"] == "kasgate-receipt-v1"
    assert receipt["payment_kind"] == "channel"
    assert receipt["channel_id"] == channel_id
    assert receipt["sequence"] == sequence
    assert receipt["settled_sompi"] == settled_sompi
    assert receipt["endpoint_slug"] == slug
    assert receipt["response_status"] == status
    assert receipt["key_id"] == TEST_RECEIPT_PUBKEY_HEX
    assert receipt["settled_at"].endswith("Z") and len(receipt["settled_at"]) == 24
    assert receipt["response_sha256"] == hashlib.sha256(body).hexdigest()
    assert len(receipt["gateway_signature"]) == 128
    assert _verify(receipt, body)
    assert receipt_lookup_id(receipt) == f"channel:{channel_id}:{sequence}"


async def test_buffered_channel_paid_call_issues_header_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
) -> None:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    response = await client.get("/p/weather?city=hanoi", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    assert HEADER_PAYMENT_RESPONSE not in response.headers
    receipt = _b64(response.headers[HEADER_RECEIPT])
    _assert_channel_receipt(receipt, BODY, slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=200)
    assert response.headers[HEADER_RESPONSE_HASH] == receipt["response_sha256"]
    empty = hashlib.sha256(b"").hexdigest()
    assert receipt["request_sha256"] == request_fingerprint("GET", "/p/weather?city=hanoi", empty)
    stored = json.loads(await redis.get(_stored_key(COVENANT, 1)))
    assert stored == receipt
    ttl = await redis.ttl(_stored_key(COVENANT, 1))
    assert 7 * 24 * 3600 < ttl <= RECEIPT_TTL_SECONDS
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)


async def test_hash_binds_the_body_and_fixture_key_verifies(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
) -> None:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    receipt = _b64((await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))).headers[HEADER_RECEIPT])
    assert _verify(receipt, BODY)
    assert not _verify(receipt, b"x" + BODY[1:])
    assert not _verify({**receipt, "sequence": 2}, BODY)
    assert not _verify({**receipt, "settled_sompi": PRICE_SOMPI + 1}, BODY)
    other = "00" * 31 + "07"
    from app.bip340 import public_key_from_secret

    assert not _verify(receipt, BODY, public_key_from_secret(bytes.fromhex(other)).hex())


async def test_kaspa_node_endpoint_gets_a_header_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
) -> None:
    seed = await seed_endpoint(sessionmaker, slug="node-rpc", address=OTHER_ADDRESS)
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.slug == "node-rpc")
            .values(agent_roles=["kaspa-node"], channels_enabled=True)
        )
        await session.commit()
    await insert_channel(sessionmaker, seed, covenant=NODE_COVENANT)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    response = await client.get("/p/node-rpc", headers=voucher_header(1, PRICE_SOMPI, covenant=NODE_COVENANT))
    assert response.status_code == 200
    receipt = _b64(response.headers[HEADER_RECEIPT])
    _assert_channel_receipt(
        receipt,
        BODY,
        slug="node-rpc",
        sequence=1,
        settled_sompi=PRICE_SOMPI,
        status=200,
        channel_id=NODE_COVENANT,
        expect_response_bytes=True,
    )
    assert json.loads(await redis.get(_stored_key(NODE_COVENANT, 1))) == receipt


async def test_streamed_channel_receipt_in_trailer(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)

    async def chunks() -> Any:
        yield b'{"a":'
        yield b"1}"

    source = StreamingResponse(chunks(), status_code=200)
    out = await finalize_channel_response(
        source,
        _request(),
        redis,
        "weather",
        channel_id=COVENANT,
        sequence=1,
        settled_sompi=PRICE_SOMPI,
    )
    assert isinstance(out, ReceiptStreamingResponse)
    assert out.headers["Trailer"] == HEADER_RECEIPT
    assert HEADER_RESPONSE_HASH not in out.headers
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    await out({"type": "http", "extensions": {"http.response.trailers": {}}}, receive, send)
    body = b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
    trailer = next(m for m in sent if m["type"] == "http.response.trailers")
    name, value = trailer["headers"][0]
    assert name == b"x-kasgate-receipt"
    receipt = _b64(value.decode())
    _assert_channel_receipt(receipt, body, slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=200)
    assert json.loads(await redis.get(_stored_key(COVENANT, 1))) == receipt


async def test_aborted_stream_issues_no_channel_receipt(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)

    async def chunks() -> Any:
        yield b"partial"
        raise RuntimeError("upstream dropped")

    source = StreamingResponse(chunks(), status_code=200)
    out = await finalize_channel_response(
        source,
        _request(),
        redis,
        "weather",
        channel_id=COVENANT,
        sequence=1,
        settled_sompi=PRICE_SOMPI,
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    with contextlib.suppress(RuntimeError):
        await out({"type": "http", "extensions": {"http.response.trailers": {}}}, receive, send)
    assert all(m["type"] != "http.response.trailers" for m in sent)
    assert await redis.get(_stored_key(COVENANT, 1)) is None


async def test_402_issues_no_channel_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    redis: FakeAsyncRedis,
) -> None:
    await insert_channel(sessionmaker, seeded)
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert HEADER_RECEIPT not in response.headers
    assert HEADER_RESPONSE_HASH not in response.headers
    rejected = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI + 1))
    assert rejected.status_code == 402
    assert HEADER_RECEIPT not in rejected.headers
    assert await redis.get(_stored_key(COVENANT, 1)) is None
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_paid_4xx_gets_channel_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
) -> None:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(404, content=b"nope")
    paid_4xx = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert paid_4xx.status_code == 404
    receipt = _b64(paid_4xx.headers[HEADER_RECEIPT])
    _assert_channel_receipt(receipt, b"nope", slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=404)
    assert paid_4xx.headers[HEADER_RESPONSE_HASH] == receipt["response_sha256"]


async def test_upstream_502_gets_channel_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
) -> None:
    """A real upstream failure (connection refused) after a committed voucher must still issue a 502 receipt."""
    await insert_channel(sessionmaker, seeded)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    upstream.handler = boom
    failed = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert failed.status_code == 502
    assert failed.json()["error"] == "upstream_error"
    receipt = _b64(failed.headers[HEADER_RECEIPT])
    _assert_channel_receipt(receipt, failed.content, slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=502)
    assert failed.headers[HEADER_RESPONSE_HASH] == receipt["response_sha256"]
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)
    assert json.loads(await redis.get(_stored_key(COVENANT, 1))) == receipt


async def test_sign_failure_keeps_voucher_and_unchanged_response(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("sign failed")

    monkeypatch.setattr("app.receipts.sign_channel_receipt", boom)
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    assert response.content == BODY
    assert HEADER_RECEIPT not in response.headers
    assert HEADER_RESPONSE_HASH in response.headers
    assert await redis.get(_stored_key(COVENANT, 1)) is None
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)


async def test_redis_failure_keeps_voucher_and_in_band_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr("app.receipts.store_receipt", boom)
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    assert response.content == BODY
    receipt = _b64(response.headers[HEADER_RECEIPT])
    _assert_channel_receipt(receipt, BODY, slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=200)
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)


async def test_duplicate_store_keeps_the_original_channel_receipt(redis: FakeAsyncRedis) -> None:
    first = {
        "payment_kind": "channel",
        "channel_id": COVENANT,
        "sequence": 1,
        "response_sha256": "a" * 64,
    }
    second = {**first, "response_sha256": "b" * 64}
    await store_receipt(redis, first)
    await store_receipt(redis, second)
    assert json.loads(await redis.get(_stored_key(COVENANT, 1)))["response_sha256"] == "a" * 64
    assert await redis.ttl(_stored_key(COVENANT, 1)) > 0


async def test_onchain_and_prepaid_receipts_stay_phase1_shape(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
    app: FastAPI,
) -> None:
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    tx = _tx("phase1-unchanged")
    onchain = await client.get("/p/weather", headers=await paid_headers(client, tx))
    assert onchain.status_code == 200
    assert HEADER_RECEIPT not in onchain.headers
    payment = _b64(onchain.headers[HEADER_PAYMENT_RESPONSE])
    receipt = payment["extensions"]["kasgate"]["receipt"]
    assert set(receipt) == PHASE1_RECEIPT_KEYS
    assert "payment_kind" not in receipt
    assert "channel_id" not in receipt
    assert "sequence" not in receipt
    assert "settled_sompi" not in receipt
    assert receipt["txid"] == tx
    assert _verify(receipt, BODY)
    assert json.loads(await redis.get(receipt_redis_key(tx))) == receipt

    debit_id = "11111111-1111-1111-1111-111111111111"
    prepaid = Response(content=BODY, status_code=200)
    prepaid.headers[HEADER_PREPAID_RECEIPT] = base64.b64encode(
        json.dumps(
            {"debitId": debit_id, "nonce": "n", "amountSompi": "5", "balanceSompi": "9", "status": "debited"}
        ).encode()
    ).decode()
    from app.receipts import finalize_settled_response

    out = await finalize_settled_response(prepaid, _request(), redis, "weather")
    assert HEADER_RECEIPT not in out.headers
    nested = _b64(out.headers[HEADER_PREPAID_RECEIPT])["receipt"]
    assert set(nested) == PHASE1_RECEIPT_KEYS
    assert nested["txid"] == f"prepaid:{debit_id}"
    assert "payment_kind" not in nested
    assert _verify(nested, BODY)
