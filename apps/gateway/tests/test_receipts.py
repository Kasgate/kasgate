"""kasgate-receipt-v1: signing, header placement, trailer, lookup. Offline, fixture keypair only."""

import base64
import contextlib
import hashlib
import json
import uuid
from typing import Any

import httpx
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from starlette.requests import Request

from app.bip340 import public_key_from_secret, sign_schnorr, verify_schnorr
from app.config import get_settings
from app.receipts import (
    ReceiptStreamingResponse,
    finalize_settled_response,
    receipt_digest,
    request_fingerprint,
)
from app.schemas import (
    HEADER_PAYMENT_RESPONSE,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
)
from tests.conftest import Seed, SettingsOverride, StubEngine, Upstream, paid_headers
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX

BODY = b'{"price":"0.1"}'


def _tx(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _b64(value: str) -> dict[str, Any]:
    decoded = json.loads(base64.b64decode(value))
    assert isinstance(decoded, dict)
    return decoded


def _verify(receipt: dict[str, Any], body: bytes, pubkey: str = TEST_RECEIPT_PUBKEY_HEX) -> bool:
    fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
    if receipt["scheme"] != "kasgate-receipt-v1" or hashlib.sha256(body).hexdigest() != fields["response_sha256"]:
        return False
    return verify_schnorr(receipt_digest(fields), bytes.fromhex(pubkey), bytes.fromhex(receipt["gateway_signature"]))


def test_fixture_pubkey_matches_secret() -> None:
    assert public_key_from_secret(bytes.fromhex(TEST_RECEIPT_SECRET_HEX)).hex() == TEST_RECEIPT_PUBKEY_HEX


def test_bip340_vector_zero_signature() -> None:
    signature = sign_schnorr(bytes(32), bytes.fromhex(TEST_RECEIPT_SECRET_HEX), bytes(32))
    assert signature.hex() == (
        "e907831f80848d1069a5371b402410364bdf1c5f8307b0084c55f1ce2dca8215"
        "25f66a4a85ea8b71e482a74f382d2ce5ebeee8fdb2172f477df4900d310536c0"
    )


def test_request_fingerprint_format() -> None:
    empty = hashlib.sha256(b"").hexdigest()
    expected = hashlib.sha256(f"GET\n/p/x?a=b:c\n{empty}".encode()).hexdigest()
    assert request_fingerprint("get", "/p/x?a=b:c", empty) == expected


async def test_onchain_receipt_in_payment_response_and_lookup(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    tx = _tx("receipt-ok")
    headers = await paid_headers(client, tx)
    response = await client.get("/p/weather?city=hanoi", headers=headers)
    assert response.status_code == 200
    receipt = _b64(response.headers[HEADER_PAYMENT_RESPONSE])["extensions"]["kasgate"]["receipt"]
    assert receipt["txid"] == tx
    assert receipt["endpoint_slug"] == "weather"
    assert receipt["response_status"] == 200
    assert receipt["key_id"] == TEST_RECEIPT_PUBKEY_HEX
    assert receipt["settled_at"].endswith("Z") and len(receipt["settled_at"]) == 24
    assert receipt["response_sha256"] == response.headers[HEADER_RESPONSE_HASH]
    empty = hashlib.sha256(b"").hexdigest()
    assert receipt["request_sha256"] == request_fingerprint("GET", "/p/weather?city=hanoi", empty)
    assert len(receipt["gateway_signature"]) == 128
    assert _verify(receipt, response.content)
    assert "transaction" in _b64(response.headers[HEADER_PAYMENT_RESPONSE]) or "txId" in _b64(
        response.headers[HEADER_PAYMENT_RESPONSE]
    )

    looked_up = await client.get(f"/v1/receipts/{tx}")
    assert looked_up.status_code == 200
    assert looked_up.json() == receipt
    assert (await client.get(f"/v1/receipts/{_tx('unknown')}")).status_code == 404
    assert (await client.get("/v1/receipts/not-a-txid")).status_code == 404


async def test_tampering_fails_verification(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    response = await client.get("/p/weather", headers=await paid_headers(client, _tx("tamper")))
    receipt = _b64(response.headers[HEADER_PAYMENT_RESPONSE])["extensions"]["kasgate"]["receipt"]
    assert _verify(receipt, BODY)
    assert not _verify(receipt, b"x" + BODY[1:])
    assert not _verify({**receipt, "txid": _tx("other")}, BODY)
    assert not _verify({**receipt, "response_status": 201}, BODY)
    other = public_key_from_secret(bytes.fromhex("00" * 31 + "07")).hex()
    assert not _verify(receipt, BODY, other)


async def test_paid_4xx_gets_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    upstream.handler = lambda request: httpx.Response(404, content=b"nope")
    response = await client.get("/p/weather", headers=await paid_headers(client, _tx("r404")))
    assert response.status_code == 404
    receipt = _b64(response.headers[HEADER_PAYMENT_RESPONSE])["extensions"]["kasgate"]["receipt"]
    assert receipt["response_status"] == 404
    assert _verify(receipt, b"nope")


async def test_paid_upstream_502_gets_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    upstream.handler = boom
    response = await client.get("/p/weather", headers=await paid_headers(client, _tx("r502")))
    assert response.status_code == 502
    assert response.json()["error"] == "upstream_error"
    receipt = _b64(response.headers[HEADER_PAYMENT_RESPONSE])["extensions"]["kasgate"]["receipt"]
    assert receipt["response_status"] == 502
    assert _verify(receipt, response.content)


async def test_402_has_no_receipt_or_hash(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert HEADER_RESPONSE_HASH not in response.headers
    assert HEADER_PAYMENT_RESPONSE not in response.headers
    assert (await client.get("/v1/receipts/" + _tx("none"))).status_code == 404


async def test_unset_key_issues_no_receipt(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, upstream: Upstream
) -> None:
    upstream.handler = lambda request: httpx.Response(200, content=BODY)
    tx = _tx("nokey")
    response = await client.get("/p/weather", headers=await paid_headers(client, tx))
    assert response.status_code == 200
    assert "receipt" not in json.dumps(_b64(response.headers[HEADER_PAYMENT_RESPONSE]))
    assert (await client.get(f"/v1/receipts/{tx}")).status_code == 404
    page = (await client.get("/.well-known/x402")).json()
    assert page["receipt_signing_pubkey"] is None


async def test_well_known_publishes_keys(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    for path in ("/.well-known/x402", "/v1/catalog"):
        page = (await client.get(path)).json()
        assert page["receipt_signing_pubkey"] == TEST_RECEIPT_PUBKEY_HEX
        entry = page["receipt_signing_pubkeys"][0]
        assert entry["key_id"] == entry["pubkey"] == TEST_RECEIPT_PUBKEY_HEX
        assert entry["valid_until"] is None


def _request(path: str = "/p/weather", query: bytes = b"") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query,
            "headers": [],
            "state": {},
        }
    )


async def test_prepaid_receipt_header_gets_nested_receipt(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    debit_id = str(uuid.uuid4())
    original = {"debitId": debit_id, "nonce": "n", "amountSompi": "5", "balanceSompi": "9", "status": "debited"}
    response = Response(content=BODY, status_code=200)
    response.headers[HEADER_PREPAID_RECEIPT] = base64.b64encode(json.dumps(original).encode()).decode()
    out = await finalize_settled_response(response, _request(), redis, "weather")
    value = _b64(out.headers[HEADER_PREPAID_RECEIPT])
    assert {k: value[k] for k in original} == original
    assert value["receipt"]["txid"] == f"prepaid:{debit_id}"
    assert _verify(value["receipt"], BODY)
    assert out.headers[HEADER_RESPONSE_HASH] == hashlib.sha256(BODY).hexdigest()


async def test_streamed_receipt_in_trailer(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    tx = _tx("stream")

    async def chunks() -> Any:
        yield b'{"a":'
        yield b"1}"

    source = StreamingResponse(chunks(), status_code=200)
    source.headers[HEADER_PAYMENT_RESPONSE] = base64.b64encode(json.dumps({"transaction": tx}).encode()).decode()
    out = await finalize_settled_response(source, _request(), redis, "weather")
    assert isinstance(out, ReceiptStreamingResponse)
    assert out.headers["Trailer"] == HEADER_RECEIPT
    assert HEADER_RESPONSE_HASH not in out.headers
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    await out({"type": "http", "extensions": {"http.response.trailers": {}}}, receive, send)
    assert sent[0]["trailers"] is True
    body = b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
    trailer = next(m for m in sent if m["type"] == "http.response.trailers")
    name, value = trailer["headers"][0]
    assert name == b"x-kasgate-receipt"
    receipt = _b64(value.decode())
    assert receipt["txid"] == tx and _verify(receipt, body)
    assert json.loads(await redis.get(f"kasgate:receipt:{tx}")) == receipt


async def test_aborted_stream_sends_no_trailer(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    tx = _tx("abort")

    async def chunks() -> Any:
        yield b"partial"
        raise RuntimeError("upstream dropped")

    source = StreamingResponse(chunks(), status_code=200)
    source.headers[HEADER_PAYMENT_RESPONSE] = base64.b64encode(json.dumps({"transaction": tx}).encode()).decode()
    out = await finalize_settled_response(source, _request(), redis, "weather")
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    with contextlib.suppress(RuntimeError):
        await out({"type": "http", "extensions": {"http.response.trailers": {}}}, receive, send)
    assert all(m["type"] != "http.response.trailers" for m in sent)
    assert await redis.get(f"kasgate:receipt:{tx}") is None


FORGED = "Zm9yZ2Vk"


async def test_upstream_cannot_plant_receipt_header() -> None:
    from app.proxy import PreparedUpstream, _call_upstream

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=BODY, headers=[(HEADER_RECEIPT, FORGED), ("Trailer", HEADER_RECEIPT), ("X-Ok", "1")]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        prepared = PreparedUpstream(url=httpx.URL("http://upstream.test/x"), headers=[], body=b"")
        result = await _call_upstream(http, "GET", prepared)
    names = {name.lower() for name, _ in result.headers}
    assert HEADER_RECEIPT.lower() not in names
    assert "x-ok" in names


async def test_streamed_opening_headers_drop_planted_receipt(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)

    async def chunks() -> Any:
        yield BODY

    source = StreamingResponse(chunks(), status_code=200)
    source.headers[HEADER_RECEIPT] = FORGED
    source.headers[HEADER_PAYMENT_RESPONSE] = base64.b64encode(json.dumps({"transaction": _tx("p")}).encode()).decode()
    out = await finalize_settled_response(source, _request(), redis, "weather")
    assert HEADER_RECEIPT not in out.headers
    assert out.headers["Trailer"] == HEADER_RECEIPT


async def test_buffered_response_drops_planted_receipt(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    response = Response(content=BODY, status_code=200)
    response.headers[HEADER_RECEIPT] = FORGED
    response.headers[HEADER_PAYMENT_RESPONSE] = base64.b64encode(
        json.dumps({"transaction": _tx("b")}).encode()
    ).decode()
    out = await finalize_settled_response(response, _request(), redis, "weather")
    assert HEADER_RECEIPT not in out.headers


def test_invalid_signing_keys_fail_settings_load(override_settings: SettingsOverride) -> None:
    import pytest

    curve_order = "fffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141"
    for bad in ("0" * 64, curve_order):
        with pytest.raises(ValueError, match="not a valid BIP-340 secret") as info:
            override_settings(receipt_signing_key=bad)
            get_settings()
        assert bad not in str(info.value)
    get_settings.cache_clear()


async def test_second_store_keeps_first_receipt(redis: FakeAsyncRedis) -> None:
    from app.receipts import store_receipt

    tx = _tx("first-write")
    await store_receipt(redis, {"txid": tx, "response_sha256": "a" * 64})
    await store_receipt(redis, {"txid": tx, "response_sha256": "b" * 64})
    assert json.loads(await redis.get(f"kasgate:receipt:{tx}"))["response_sha256"] == "a" * 64
    assert await redis.ttl(f"kasgate:receipt:{tx}") > 0


async def test_receipt_lookup_is_rate_limited(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride
) -> None:
    override_settings(rl_receipt_lookup_per_minute=2)
    statuses = [(await client.get(f"/v1/receipts/{_tx('rl')}")).status_code for _ in range(3)]
    assert statuses == [404, 404, 429]
