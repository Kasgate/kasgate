"""Directory edge caching, payment route load protection and payment header validation."""

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest
from starlette.types import Receive, Scope, Send

from app.load_protection import (
    MAX_X402_HEADER_BYTES,
    DirectoryCacheMiddleware,
    LoadProtectionMiddleware,
    has_invalid_payment_header,
)
from app.mpp import MPP_MAX_HEADER_BYTES
from app.schemas import MAX_HEADER_BYTES
from tests.conftest import Seed, SettingsOverride, Upstream, make_asgi_client, paid_headers
from tests.test_kaspa_x402_interop_shapes import _make_payment
from tests.test_mpp_kaspa import _encode_credential, _parse_www_authenticate_headers
from tests.test_proxy_exact_v2 import fetch_envelope

INVALID = {"error": "invalid_payment_header", "detail": "Invalid payment header."}


def b64(value: object) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


async def test_anonymous_directory_is_edge_cacheable(client: httpx.AsyncClient, seeded: Seed) -> None:
    for path in ("/v1/directory", "/v1/directory?max_kas=100"):
        for extra in ({}, {"Origin": "https://example.com"}):
            response = await client.get(path, headers=extra)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "public, s-maxage=45, stale-while-revalidate=60"
            assert "set-cookie" not in response.headers
            assert "origin" not in response.headers.get("vary", "").lower()
            if extra:
                assert response.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize(
    "header",
    ["Authorization", "Cookie", "X-API-Key", "X-KasGate-Prepaid", "X-KasGate-Agent-Key", "PAYMENT-SIGNATURE"],
)
async def test_credentialed_directory_is_not_shared(client: httpx.AsyncClient, seeded: Seed, header: str) -> None:
    response = await client.get("/v1/directory", headers={header: "private-value"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


async def test_directory_response_setting_cookie_is_not_shared() -> None:
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"set-cookie", b"session=1"), (b"cache-control", b"public")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = DirectoryCacheMiddleware(inner)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=middleware), base_url="http://test") as c:
        response = await c.get("/v1/directory")
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    ("method", "path", "ip_setting", "route_setting"),
    [
        ("POST", "/v1/pay/sessions", "rl_checkout_per_ip_per_minute", "rl_checkout_per_route_per_minute"),
        (
            "POST",
            "/v1/pay/links/public/missing/sessions",
            "rl_checkout_per_ip_per_minute",
            "rl_checkout_per_route_per_minute",
        ),
        ("POST", "/v1/pos/charges", "rl_checkout_per_ip_per_minute", "rl_checkout_per_route_per_minute"),
        ("GET", "/p/weather", "rl_proxy_per_ip_per_minute", "rl_proxy_per_route_per_minute"),
    ],
)
async def test_per_ip_and_per_route_limits(
    client: httpx.AsyncClient,
    seeded: Seed,
    override_settings: SettingsOverride,
    method: str,
    path: str,
    ip_setting: str,
    route_setting: str,
) -> None:
    override_settings(**{ip_setting: 2, route_setting: 3})
    for _ in range(2):
        assert (await client.request(method, path)).status_code != 429
    # An untrusted peer cannot choose another bucket with X-Forwarded-For.
    limited = await client.request(method, path, headers={"X-Forwarded-For": "198.51.100.7"})
    assert limited.status_code == 429
    retry = int(limited.headers["retry-after"])
    assert 1 <= retry <= 60
    assert limited.json() == {"error": "rate_limited", "detail": "Too many requests.", "retry_after": retry}

    async with make_asgi_client(client, "203.0.113.10") as other:
        assert (await other.request(method, path)).status_code != 429
    async with make_asgi_client(client, "203.0.113.11") as third:
        shared = await third.request(method, path, headers={"Origin": "https://example.com"})
        assert shared.status_code == 429
        assert shared.json()["error"] == "rate_limited"
        assert shared.headers["retry-after"].isdigit()
        # Other routes have independent budgets.
        assert (await third.get("/v1/directory")).status_code == 200
        if not path.startswith("/p/"):
            assert (await third.get("/p/weather")).status_code == 402


async def test_trusted_proxy_client_ip_is_used(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride
) -> None:
    override_settings(trusted_proxy_ips='["127.0.0.1"]', rl_proxy_per_ip_per_minute=1)
    first = {"X-Forwarded-For": "198.51.100.1"}
    assert (await client.get("/p/weather", headers=first)).status_code == 402
    assert (await client.get("/p/weather/sub", headers=first)).status_code == 429
    assert (await client.get("/p/weather", headers={"X-Forwarded-For": "198.51.100.2"})).status_code == 402


async def test_disabled_rate_limits_and_preflight(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, override_settings: SettingsOverride
) -> None:
    preflight = {"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"}
    assert (await client.options("/v1/pay/sessions", headers=preflight)).status_code == 200
    assert await redis.keys("kasgate:rl:load_*") == []
    override_settings(rate_limit_enabled="false", rl_proxy_per_ip_per_minute=1)
    for _ in range(3):
        assert (await client.get("/p/weather")).status_code == 402
    assert await redis.keys("kasgate:rl:load_*") == []


@pytest.mark.parametrize(
    ("method", "path", "setting"),
    [
        ("GET", "/p/weather", "proxy_max_inflight"),
        ("POST", "/v1/pay/sessions", "checkout_max_inflight"),
    ],
)
async def test_load_shedding_releases_slots(
    override_settings: SettingsOverride, method: str, path: str, setting: str
) -> None:
    override_settings(rate_limit_enabled="false", **{setting: 1})
    entered = asyncio.Event()
    release = asyncio.Event()
    fail = False

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        await release.wait()
        if fail:
            raise RuntimeError("failed")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = LoadProtectionMiddleware(inner)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=middleware), base_url="http://test") as c:
        pending = asyncio.create_task(c.request(method, path))
        await asyncio.wait_for(entered.wait(), 5)
        shed = await c.request(method, path)
        assert shed.status_code == 503
        assert shed.headers["retry-after"] == "1"
        assert shed.json() == {
            "error": "service_unavailable",
            "detail": "Service temporarily unavailable.",
            "retry_after": 1,
        }
        release.set()
        assert (await pending).status_code == 200
        assert middleware.inflight == {}
        fail = True
        with pytest.raises(RuntimeError):
            await c.request(method, path)
        assert middleware.inflight == {}
        fail = False
        assert (await c.request(method, path)).status_code == 200


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PAYMENT-SIGNATURE", "secret-marker !!!"),
        ("PAYMENT-SIGNATURE", b64({"unexpected": "secret-marker"})),
        ("PAYMENT-SIGNATURE", b64(["secret-marker"])),
        ("PAYMENT-SIGNATURE", b64({"x402Version": 2, "accepted": {}, "payload": "secret-marker"})),
        ("PAYMENT-SIGNATURE", "A" * (MAX_X402_HEADER_BYTES + 1)),
        ("PAYMENT-SIGNATURE", base64.b64encode(b" " * MAX_HEADER_BYTES).decode()[: MAX_HEADER_BYTES + 1]),
        ("X-PAYMENT", "secret-marker !!!"),
        ("X-PAYMENT", ""),
        ("X-PAYMENT", b64(["secret-marker"])),
        ("X-PAYMENT", "A" * (MAX_X402_HEADER_BYTES + 1)),
        ("Authorization", "Payment secret-marker !!!"),
        ("Authorization", "payment " + base64.urlsafe_b64encode(b'{"secret-marker":1}').decode().rstrip("=")),
        ("Authorization", "Payment"),
        ("Authorization", "Payment " + "A" * MPP_MAX_HEADER_BYTES),
    ],
)
async def test_invalid_payment_headers_return_clean_400(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, name: str, value: str
) -> None:
    response = await client.get("/p/weather", headers={name: value})
    assert response.status_code == 400, response.text
    assert response.json() == INVALID
    assert "secret-marker" not in response.text
    assert "PAYMENT-REQUIRED" not in response.headers
    assert await redis.keys("kasgate:nonce:*") == []


async def test_oversized_headers_are_rejected_before_parsing(
    client: httpx.AsyncClient, seeded: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("oversized header was parsed")

    monkeypatch.setattr("app.load_protection.decode_header_json", fail)
    monkeypatch.setattr("app.load_protection.parse_mpp_authorization", fail)
    for name, value in (
        ("PAYMENT-SIGNATURE", "A" * (MAX_X402_HEADER_BYTES + 1)),
        ("X-PAYMENT", "A" * (MAX_X402_HEADER_BYTES + 1)),
        ("Authorization", "Payment " + "A" * MPP_MAX_HEADER_BYTES),
    ):
        response = await client.get("/p/weather", headers={name: value})
        assert response.status_code == 400
        assert response.json() == INVALID


async def test_valid_payment_headers_still_work(client: httpx.AsyncClient, seeded: Seed) -> None:
    paid = await client.get("/p/weather", headers=await paid_headers(client))
    assert paid.status_code == 200, paid.text

    initial = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(initial)["charge"]
    credential = _encode_credential(charge, {"type": "txid", "txid": "77" * 32})
    mpp = await client.get("/p/weather", headers={"Authorization": credential})
    assert mpp.status_code != 400, mpp.text

    legacy = await client.get("/p/weather", headers={"X-PAYMENT": b64({"x402Version": 1, "payload": {}})})
    assert legacy.status_code == 400
    assert legacy.json() == INVALID
    bearer = await client.get("/p/weather", headers={"Authorization": "Bearer upstream-token"})
    assert bearer.status_code == 402


async def test_large_valid_transaction_header_is_still_accepted(client: httpx.AsyncClient, seeded: Seed) -> None:
    # Larger than 16 KiB but within the existing SDK limit: the gateway proceeds to normal payment verification.
    headers = await paid_headers(client)
    data = json.loads(base64.b64decode(headers["PAYMENT-SIGNATURE"]))
    data["rawTx"] = json.dumps({"padding": "x" * 18_000})
    header = b64(data)
    assert 16 * 1024 < len(header) <= MAX_HEADER_BYTES
    response = await client.get("/p/weather", headers={"PAYMENT-SIGNATURE": header})
    assert response.json().get("detail") != INVALID["detail"], response.text


def _padded_header(data: object, size: int) -> str:
    raw = json.dumps(data).encode()
    # Base64 length is a multiple of four. Trailing JSON whitespace pads the header without changing its content.
    raw += b" " * ((size // 4) * 3 - len(raw))
    value = base64.b64encode(raw).decode()
    assert len(value) == size
    return value


@pytest.mark.parametrize("name", ["PAYMENT-SIGNATURE", "X-PAYMENT"])
@pytest.mark.parametrize(
    "value",
    [
        b64({"unexpected": "secret-marker"}),
        b64({"x402Version": 2, "accepted": {}, "payload": "secret-marker"}),
    ],
)
async def test_alias_rejects_invalid_payment_schema(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, name: str, value: str
) -> None:
    response = await client.get("/p/weather", headers={name: value, "Origin": "https://example.com"})
    assert response.status_code == 400, response.text
    assert response.json() == INVALID
    assert "PAYMENT-REQUIRED" in response.headers["access-control-expose-headers"]
    assert await redis.keys("kasgate:nonce:*") == []


@pytest.mark.parametrize("name", ["PAYMENT-SIGNATURE", "X-PAYMENT"])
async def test_alias_uses_same_versioned_size_caps(client: httpx.AsyncClient, seeded: Seed, name: str) -> None:
    v1 = json.loads(base64.b64decode((await paid_headers(client))["PAYMENT-SIGNATURE"]))
    offer = (await fetch_envelope(client, "/p/weather")).exact_v2()
    assert offer is not None
    v2, _ = _make_payment(offer, path="/p/weather", funding_tx="55" * 32)

    def invalid(value: str) -> bool:
        return has_invalid_payment_header(
            {"type": "http", "path": "/p/weather", "headers": [(name.lower().encode(), value.encode())]}
        )

    assert not invalid(_padded_header(v1, MAX_HEADER_BYTES))
    assert not invalid(_padded_header(v2, 45_000 // 4 * 4))
    assert not invalid(_padded_header(v2, MAX_X402_HEADER_BYTES))
    oversized = [
        _padded_header(v1, MAX_HEADER_BYTES + 4),
        _padded_header(v2, MAX_X402_HEADER_BYTES + 4),
    ]
    for value in oversized:
        response = await client.get("/p/weather", headers={name: value})
        assert response.status_code == 400, response.text
        assert response.json() == INVALID


async def test_valid_v1_alias_is_accepted_and_stripped(
    client: httpx.AsyncClient, seeded: Seed, upstream: Upstream
) -> None:
    headers = await paid_headers(client)
    response = await client.get("/p/weather", headers={"X-PAYMENT": headers["PAYMENT-SIGNATURE"]})
    assert response.status_code == 200, response.text
    assert upstream.requests
    assert "x-payment" not in upstream.requests[-1].headers
    assert "payment-signature" not in upstream.requests[-1].headers


@pytest.mark.parametrize("empty_name", ["PAYMENT-SIGNATURE", "X-PAYMENT"])
async def test_both_payment_headers_rejected_even_if_one_is_empty(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, empty_name: str
) -> None:
    signature = (await paid_headers(client))["PAYMENT-SIGNATURE"]
    headers = {"PAYMENT-SIGNATURE": signature, "X-PAYMENT": signature}
    headers[empty_name] = ""
    response = await client.get("/p/weather", headers=headers)
    assert response.status_code == 400, response.text
    assert response.json() == INVALID


async def test_cors_preflight_allows_payment_alias(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.options(
        "/p/weather",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "PAYMENT-SIGNATURE, X-PAYMENT",
        },
    )
    assert response.status_code == 200
    allowed = {h.strip().lower() for h in response.headers["access-control-allow-headers"].split(",")}
    assert {"payment-signature", "x-payment"} <= allowed
