"""KasRelay P3 b3: GET /v1/receipts/channel:<id>:<seq>. Offline, fixture keypair only."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.receipts import _CHANNEL_RECEIPT_ID_RE, _TXID_RE, receipt_redis_key, store_receipt
from app.schemas import HEADER_RECEIPT
from tests.conftest import (
    PRICE_SOMPI,
    Seed,
    SettingsOverride,
    Upstream,
    make_asgi_client,
)
from tests.fixtures.receipt_test_key import TEST_RECEIPT_SECRET_HEX
from tests.test_channel_gateway import (
    COVENANT,
    insert_channel,
    set_endpoint_channels,
    voucher_header,
)
from tests.test_channel_receipts import _assert_channel_receipt, _stored_key
from tests.test_receipts import BODY, _b64, _tx

LOOKUP = f"channel:{COVENANT}:1"
PHASE1_TXID_PATTERN = r"^(?:[0-9a-f]{64}|prepaid:[0-9a-f-]{36})$"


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


async def _issue_channel_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    upstream: Upstream,
) -> dict[str, Any]:
    await insert_channel(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    return _b64(response.headers[HEADER_RECEIPT])


def test_channel_lookup_regex_caps_sequence_at_19_digits() -> None:
    assert _CHANNEL_RECEIPT_ID_RE.fullmatch(f"channel:{COVENANT}:9{'9' * 18}")
    assert not _CHANNEL_RECEIPT_ID_RE.fullmatch(f"channel:{COVENANT}:1{'0' * 19}")


def test_txid_lookup_regex_is_unchanged() -> None:
    assert _TXID_RE.pattern == PHASE1_TXID_PATTERN


async def test_stored_channel_receipt_round_trips_byte_identical(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    redis: FakeAsyncRedis,
) -> None:
    issued = await _issue_channel_receipt(client, sessionmaker, seeded, upstream)
    looked_up = await client.get(f"/v1/receipts/{LOOKUP}")
    assert looked_up.status_code == 200
    assert looked_up.headers["Cache-Control"] == "public, max-age=60"
    assert looked_up.headers["content-type"].startswith("application/json")
    assert looked_up.json() == issued
    stored = await redis.get(_stored_key(COVENANT, 1))
    assert stored is not None
    text = stored if isinstance(stored, str) else stored.decode("utf-8")
    assert looked_up.content == text.encode("utf-8")
    _assert_channel_receipt(looked_up.json(), BODY, slug="weather", sequence=1, settled_sompi=PRICE_SOMPI, status=200)


async def test_url_encoded_colons_return_the_same_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
) -> None:
    issued = await _issue_channel_receipt(client, sessionmaker, seeded, upstream)
    encoded = quote(LOOKUP, safe="")
    assert "%3A" in encoded and ":" not in encoded
    looked_up = await client.get(f"/v1/receipts/{encoded}")
    assert looked_up.status_code == 200
    assert looked_up.json() == issued
    assert looked_up.headers["Cache-Control"] == "public, max-age=60"


@pytest.mark.parametrize(
    "receipt_id",
    [
        f"channel:{COVENANT.upper()}:1",
        f"channel:{COVENANT[:32].upper() + COVENANT[32:]}:1",
        f"channel:{COVENANT}:01",
        f"channel:{COVENANT}:001",
        f"channel:{COVENANT}:0",
        f"channel:{COVENANT[:-1]}:1",
        f"channel:{COVENANT}a:1",
        f"channel:{COVENANT}:",
        f"channel:{COVENANT}",
        f"channels:{COVENANT}:1",
        f"channel:{COVENANT}:-1",
        f"channel:{COVENANT}:1.0",
        "not-a-receipt-id",
        f"channel:{COVENANT}:1{'0' * 19}",
    ],
    ids=[
        "uppercase-hex",
        "mixed-case-hex",
        "leading-zero-01",
        "leading-zero-001",
        "sequence-zero",
        "id-too-short",
        "id-too-long",
        "empty-sequence",
        "missing-sequence",
        "wrong-prefix",
        "negative-sequence",
        "non-integer-sequence",
        "garbage",
        "sequence-20-digits",
    ],
)
async def test_malformed_channel_lookup_id_is_404(client: httpx.AsyncClient, receipt_id: str) -> None:
    response = await client.get(f"/v1/receipts/{receipt_id}")
    assert response.status_code == 404
    assert response.json() == {"error": "receipt_not_found"}


async def test_missing_or_expired_channel_receipt_is_404(
    client: httpx.AsyncClient, redis: FakeAsyncRedis, channels_on: None
) -> None:
    missing = await client.get(f"/v1/receipts/{LOOKUP}")
    assert missing.status_code == 404
    assert missing.json() == {"error": "receipt_not_found"}
    await store_receipt(
        redis,
        {
            "payment_kind": "channel",
            "channel_id": COVENANT,
            "sequence": 1,
            "response_sha256": "a" * 64,
        },
    )
    assert await redis.get(_stored_key(COVENANT, 1)) is not None
    await redis.expire(_stored_key(COVENANT, 1), 0)
    expired = await client.get(f"/v1/receipts/{LOOKUP}")
    assert expired.status_code == 404
    assert expired.json() == {"error": "receipt_not_found"}


async def test_channel_lookup_redis_error_is_503(
    client: httpx.AsyncClient, redis: FakeAsyncRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: Any, **kwargs: Any) -> None:
        raise RedisError("down")

    monkeypatch.setattr(redis, "get", down)
    response = await client.get(f"/v1/receipts/{LOOKUP}")
    assert response.status_code == 503
    assert response.json() == {"error": "service_unavailable"}


async def test_channel_receipt_lookup_is_rate_limited(
    client: httpx.AsyncClient, override_settings: SettingsOverride
) -> None:
    override_settings(rl_receipt_lookup_per_minute=2)
    isolated = make_asgi_client(client, "203.0.113.50")
    try:
        statuses = [(await isolated.get(f"/v1/receipts/{LOOKUP}")).status_code for _ in range(3)]
        assert statuses == [404, 404, 429]
    finally:
        await isolated.aclose()


async def test_txid_and_prepaid_lookups_are_unchanged(
    client: httpx.AsyncClient, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    tx = _tx("lookup-regression")
    prepaid = f"prepaid:{'abcd1234-ab12-ab12-ab12-abcd1234abcd'}"
    onchain = {"txid": tx, "scheme": "kasgate-receipt-v1", "response_sha256": "a" * 64}
    prepaid_receipt = {"txid": prepaid, "scheme": "kasgate-receipt-v1", "response_sha256": "b" * 64}
    await store_receipt(redis, onchain)
    await store_receipt(redis, prepaid_receipt)

    found_tx = await client.get(f"/v1/receipts/{tx}")
    assert found_tx.status_code == 200
    assert found_tx.headers["Cache-Control"] == "public, max-age=60"
    assert found_tx.json() == json.loads(await redis.get(receipt_redis_key(tx)))  # type: ignore[arg-type]
    assert found_tx.content == str(await redis.get(receipt_redis_key(tx))).encode("utf-8")

    found_prepaid = await client.get(f"/v1/receipts/{prepaid}")
    assert found_prepaid.status_code == 200
    assert found_prepaid.json() == json.loads(await redis.get(receipt_redis_key(prepaid)))  # type: ignore[arg-type]

    encoded_prepaid = await client.get("/v1/receipts/" + quote(prepaid, safe=""))
    assert encoded_prepaid.status_code == 200
    assert encoded_prepaid.json() == found_prepaid.json()

    assert (await client.get(f"/v1/receipts/{_tx('unknown')}")).status_code == 404
    assert (await client.get("/v1/receipts/not-a-txid")).status_code == 404
    assert (await client.get(f"/v1/receipts/{tx.upper()}")).status_code == 404
    missing_prepaid = await client.get("/v1/receipts/prepaid:00000000-0000-0000-0000-000000000000")
    assert missing_prepaid.status_code == 404
    assert missing_prepaid.json() == {"error": "receipt_not_found"}
