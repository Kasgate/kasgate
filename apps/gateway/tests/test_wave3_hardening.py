"""Wave 3 Track B Round 3 hardening: M-1 (Schnorr off the event loop) and N6 (no SSRF into the gateway itself).

M-2 (staking UTXO freshness) lives in test_covenants_router.py next to the rest of the covenant API.
"""

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from app import channel_gateway, pay_checkout, proxy, receipts, security
from app.models import Endpoint
from app.proxy import RequestRejectedError, _prepare_upstream
from app.security import (
    UpstreamTargetForbiddenError,
    check_upstream_target,
    encrypt_headers,
    is_internal_path,
    normalized_upstream_path,
    own_hostnames,
)
from tests import test_channel_gateway as tcg
from tests import test_channel_receipts as tcr
from tests import test_pay_checkout as tpc
from tests import test_proxy_exact_v2 as tpe
from tests import test_receipts as tr
from tests.conftest import PRICE_SOMPI, Seed, SettingsOverride, StubEngine, Upstream
from tests.test_channel_receipts import channels_on  # noqa: F401 - fixture
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401 - fixture

OWN = "https://gw-kasgate.dagvault.io"
OWN_IP = "51.79.172.254"


# ---------------------------------------------------------------- M-1: pure-Python Schnorr never runs on the loop


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def spy(monkeypatch: pytest.MonkeyPatch, target: Any, name: str, *, delay: float = 0.0) -> list[bool]:
    """Wrap target.name; each call records whether it ran ON the event loop thread (True = blocking)."""
    original: Callable[..., Any] = getattr(target, name)
    calls: list[bool] = []

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append(_on_loop())
        if delay:
            time.sleep(delay)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapper)
    return calls


def spy_method(monkeypatch: pytest.MonkeyPatch, cls: type, name: str) -> list[bool]:
    original: Callable[..., Any] = getattr(cls, name)
    calls: list[bool] = []

    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(_on_loop())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cls, name, wrapper)
    return calls


async def test_m1_onchain_receipt_signing_is_offloaded_and_never_blocks_the_loop(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = spy(monkeypatch, receipts, "sign_receipt", delay=0.25)
    gaps: list[float] = []
    done = asyncio.Event()

    async def ticker() -> None:
        last = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    async def flow() -> None:
        try:
            await tr.test_onchain_receipt_in_payment_response_and_lookup(
                client, seeded, stub_engine, upstream, override_settings
            )
        finally:
            done.set()

    await asyncio.gather(flow(), ticker())
    assert calls and not any(calls)
    assert max(gaps) < 0.2  # the 0.25 s signature never froze the loop


async def test_m1_channel_voucher_check_and_channel_receipt_are_offloaded(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    upstream: Upstream,
    redis: FakeAsyncRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    voucher = spy(monkeypatch, proxy, "check_voucher")
    signed = spy(monkeypatch, receipts, "sign_channel_receipt")
    await tcr.test_buffered_channel_paid_call_issues_header_receipt(
        client, sessionmaker, seeded, channels_on, upstream, redis
    )
    assert voucher and not any(voucher)
    assert signed and not any(signed)


async def test_m1_streamed_channel_receipt_is_offloaded(
    app: FastAPI, redis: FakeAsyncRedis, override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed = spy(monkeypatch, receipts, "sign_channel_receipt")
    await tcr.test_streamed_channel_receipt_in_trailer(app, redis, override_settings)
    assert signed and not any(signed)


async def test_m1_channel_open_signature_check_is_offloaded(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = spy(monkeypatch, channel_gateway, "open_signature_valid")
    await tcg.test_open_inserts_only_from_verified_open_and_emits_event(
        client, sessionmaker, seeded, channels_on, monkeypatch
    )
    assert calls and not any(calls)


async def test_m1_exact_v2_verification_is_offloaded(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = spy_method(monkeypatch, StubEngine, "verify_exact_v2")
    await tpe.test_v2_payment_settles_without_platform_fee_and_returns_a_settlement_response(
        client, seeded, stub_engine, upstream, sessionmaker
    )
    assert calls and not any(calls)


async def test_m1_pay_sandbox_receipt_signing_is_offloaded(
    pay: PayHarness,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = spy(monkeypatch, pay_checkout, "sign_sandbox_receipt")
    await tpc.test_sandbox_simulate_on_demo_session_produces_bridge_payout(pay, *tpc.STABLE_RAILS[0])
    assert calls and not any(calls)


async def test_m1_pay_l1_receipt_signing_is_offloaded(
    pay: PayHarness,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = spy(monkeypatch, pay_checkout, "sign_receipt")
    await tpc.test_confirm_with_l1_txid_settles_and_issues_verifiable_receipt(pay)
    assert calls and not any(calls)


# ---------------------------------------------------------------- N6: unit


@pytest.mark.parametrize(
    "path",
    [
        "/_kasrelay/",
        "/_gatekeeper/",
        "/_demo-seller/",
        "/_anything",
        "/_",
        "/%5fkasrelay/",
        "/%5Fgatekeeper/x",
        "/%255fkasrelay/",
        "//_gatekeeper/",
        "///_demo-seller",
        "/a/../_kasrelay/",
        "/.%2e/_kasrelay",
        "/%2e%2e/%5fx",
        "/%2f_gatekeeper",
        "/\\_gatekeeper/",
        "/./_x",
        "/ _x",
    ],
)
def test_n6_internal_paths_are_detected_however_encoded(path: str) -> None:
    assert is_internal_path(path), normalized_upstream_path(path)


@pytest.mark.parametrize("path", ["/", "", "/v1/prices", "/api/_internal", "/a_b", "/internal/feeds/kaspa-network"])
def test_n6_ordinary_paths_are_not_internal(path: str) -> None:
    assert not is_internal_path(path)


@pytest.mark.parametrize(
    "url",
    [
        "https://gw-kasgate.dagvault.io/v1/health",
        "https://GW-KASGATE.DAGVAULT.IO/x",
        "https://gw-kasgate.dagvault.io./x",
        "http://gw-kasgate.dagvault.io:8080/x",
        "https://kasgate.dagvault.io/pay/v1/auto.js",
        "https://www.kasgate.dagvault.io/",
        "https://pay.origin.example/api",  # KASGATE_PUBLIC_ORIGIN
        "https://base.example/api",  # PUBLIC_BASE_URL host, non-feed path
        f"http://{OWN_IP}/hello",
        f"http://{OWN_IP}:8080/hello",
        f"http://[::ffff:{OWN_IP}]/hello",
        "https://gw-kasgate.dagvault.io/_kasrelay/",
        "https://gw-kasgate.dagvault.io/%5fgatekeeper/",
        "https://kasgate.dagvault.io//_demo-seller/x",
        "https://pay.origin.example/_anything",
        "https://base.example/v1/../_x",
        f"http://{OWN_IP}/_gatekeeper/",
        f"http://{OWN_IP}/v1/../_x",
        "http://127.0.0.1:9000/_kasrelay/",
        "http://127.0.0.1/%5fkasrelay/",
        "http://localhost/_gatekeeper/",
        "http://[::1]/_anything",
        "http://0.0.0.0/_demo-seller/",
        f"{OWN}/internal/feeds/../../_kasrelay/",
    ],
)
def test_n6_check_upstream_target_refuses_the_gateway_itself(override_settings: SettingsOverride, url: str) -> None:
    override_settings(
        public_base_url="https://base.example",
        kasgate_public_origin="https://pay.origin.example",
        gateway_public_ips=json.dumps([OWN_IP]),
    )
    with pytest.raises(UpstreamTargetForbiddenError):
        check_upstream_target(url, uuid.uuid4())


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1",
        "https://api.example.com/api/_internal",
        # /_* paths are the gateway's own business only: third-party upstreams may use them
        "https://api.example.com/_search",
        "https://example.com/_next/data/build-id/page.json",
        "https://api.example.com/_kasrelay/",
        "https://api.example.com/%5fsearch",
        "https://api.example.com//_demo-seller/x",
        "https://api.example.com/v1/../_x",
        "https://gw-kasgate.dagvault.io.evil.com/_search",
        "https://gw-kasgate.dagvault.io.evil.com/x",  # a lookalike is not the gateway (the general guard decides)
        "https://notkasgate.dagvault.io/",
        "http://51.79.172.253/x",
        f"{OWN}/internal/feeds/kaspa-network",  # the preserved self-feed exception
        f"{OWN}/internal/feeds/",
    ],
)
def test_n6_check_upstream_target_allows_others_and_the_self_feed(
    override_settings: SettingsOverride, url: str
) -> None:
    override_settings(public_base_url=OWN, gateway_public_ips=json.dumps([OWN_IP]))
    check_upstream_target(url, uuid.uuid4())


def test_n6_self_feed_exception_is_exact(override_settings: SettingsOverride) -> None:
    override_settings(public_base_url=OWN)
    for url in (
        f"{OWN}/internal/feedsx/kaspa-network",
        "http://gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
        f"{OWN}:8443/internal/feeds/kaspa-network",
        "https://user@gw-kasgate.dagvault.io/internal/feeds/kaspa-network",
        f"{OWN}/internal/feeds/%2e%2e/v1/health",
    ):
        with pytest.raises(UpstreamTargetForbiddenError):
            check_upstream_target(url, uuid.uuid4())


def test_n6_admin_flagged_merchant_may_target_the_gateway(override_settings: SettingsOverride) -> None:
    admin = uuid.uuid4()
    override_settings(
        public_base_url=OWN,
        gateway_public_ips=json.dumps([OWN_IP]),
        upstream_admin_merchant_ids=json.dumps([str(admin)]),
    )
    for url in (
        f"{OWN}/_gatekeeper/",
        f"http://{OWN_IP}/_demo-seller",
        "https://kasgate.dagvault.io/_kasrelay/",
        "http://127.0.0.1/_kasrelay/",
    ):
        check_upstream_target(url, admin)
        with pytest.raises(UpstreamTargetForbiddenError):
            check_upstream_target(url, uuid.uuid4())
        with pytest.raises(UpstreamTargetForbiddenError):
            check_upstream_target(url, None)


def test_n6_own_hostnames_include_configured_origins(override_settings: SettingsOverride) -> None:
    override_settings(public_base_url="https://Base.Example.", kasgate_public_origin="https://pay.origin.example:8443")
    names = own_hostnames()
    assert {"gw-kasgate.dagvault.io", "kasgate.dagvault.io", "base.example", "pay.origin.example"} <= names
    override_settings(public_base_url="http://localhost:8000")
    assert "localhost" not in own_hostnames()


# ---------------------------------------------------------------- N6: request time (_prepare_upstream)


def _request() -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/p/x",
        "raw_path": b"/p/x",
        "query_string": b"",
        "headers": [(b"host", b"gateway.test")],
        "scheme": "http",
        "server": ("gateway.test", 80),
        "client": ("203.0.113.9", 4242),
    }
    return Request(scope, receive)


def _endpoint(upstream_url: str, merchant_id: uuid.UUID | None = None) -> Endpoint:
    return Endpoint(
        slug="x",
        merchant_id=merchant_id or uuid.uuid4(),
        upstream_url=upstream_url,
        upstream_headers_encrypted=encrypt_headers({}),
    )


@pytest.mark.parametrize(
    ("upstream_url", "suffix"),
    [
        (f"{OWN}/v1/health", ""),
        ("https://kasgate.dagvault.io/", ""),
        (f"{OWN}/", "_kasrelay/x"),
        (OWN, "%5fgatekeeper/x"),
        (f"{OWN}/", "%255fdemo-seller"),
        (f"{OWN}/_gatekeeper/", ""),
        (f"http://{OWN_IP}/v1", ""),
        (f"http://{OWN_IP}/", "_gatekeeper/x"),
    ],
)
async def test_n6_prepare_upstream_refuses_own_targets_with_400(
    override_settings: SettingsOverride, upstream_url: str, suffix: str
) -> None:
    override_settings(public_base_url=OWN, gateway_public_ips=json.dumps([OWN_IP]))
    with pytest.raises(RequestRejectedError) as raised:
        await _prepare_upstream(_request(), _endpoint(upstream_url), suffix)
    assert (raised.value.status_code, raised.value.error) == (400, "bad_request")


@pytest.mark.parametrize(
    ("upstream_url", "suffix"),
    [
        ("https://api.upstream.test/", "_search"),
        ("https://api.upstream.test", "%5fsearch/x"),
        ("https://api.upstream.test/_next/data/", "build/page.json"),
    ],
)
async def test_n6_prepare_upstream_allows_underscore_paths_on_external_hosts(
    override_settings: SettingsOverride, upstream_url: str, suffix: str
) -> None:
    override_settings(public_base_url=OWN, gateway_public_ips=json.dumps([OWN_IP]))
    prepared = await _prepare_upstream(_request(), _endpoint(upstream_url), suffix)
    assert prepared.url.host == "api.upstream.test"


async def test_n6_hostname_resolving_to_own_ip_is_refused(
    override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_settings(public_base_url=OWN, gateway_public_ips=json.dumps([OWN_IP]))

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        address = OWN_IP if host == "sneaky.example" else "93.184.216.34"
        return [(None, None, None, None, (address, port))]

    monkeypatch.setattr(security, "_getaddrinfo", fake_getaddrinfo)
    with pytest.raises(RequestRejectedError):
        await _prepare_upstream(_request(), _endpoint("https://sneaky.example/api"), "")
    prepared = await _prepare_upstream(_request(), _endpoint("https://fine.example/api"), "")
    assert prepared.url.host == "fine.example"


async def test_n6_prepare_upstream_keeps_self_feed_and_admin_targets(override_settings: SettingsOverride) -> None:
    admin = uuid.uuid4()
    override_settings(public_base_url=OWN, upstream_admin_merchant_ids=json.dumps([str(admin)]))
    feed = await _prepare_upstream(_request(), _endpoint(f"{OWN}/internal/feeds/kaspa-network"), "")
    assert feed.self_feed is True
    with pytest.raises(RequestRejectedError):
        await _prepare_upstream(_request(), _endpoint(f"{OWN}/internal/feeds/"), "..%2f..%2f_kasrelay")
    flagged = await _prepare_upstream(_request(), _endpoint(f"{OWN}/_gatekeeper/", admin), "v1/health")
    assert str(flagged.url) == f"{OWN}/_gatekeeper/v1/health"
    assert flagged.self_feed is False


# ---------------------------------------------------------------- N6: endpoint API (create / update / import)


def _bearer(seed: Seed) -> dict[str, str]:
    return {"Authorization": f"Bearer {seed.api_key}"}


def _payload(upstream_url: str) -> dict[str, Any]:
    return {"name": "Own Target", "upstream_url": upstream_url, "price_sompi": PRICE_SOMPI, "allowed_methods": ["GET"]}


@pytest.mark.parametrize(
    "upstream_url",
    [
        "https://gw-kasgate.dagvault.io/v1/health",
        "https://kasgate.dagvault.io/",
        "https://gateway.test/v1/endpoints",  # PUBLIC_BASE_URL host in the suite
        "https://gw-kasgate.dagvault.io/_kasrelay/",
        "https://gw-kasgate.dagvault.io/_gatekeeper/",
        "https://kasgate.dagvault.io/_demo-seller/",
        "https://kasgate.dagvault.io/_anything",
        "https://gw-kasgate.dagvault.io/%5fkasrelay/",
        "https://gw-kasgate.dagvault.io//_gatekeeper/",
        f"http://{OWN_IP}/x",
        f"http://{OWN_IP}/_demo-seller/",
        "http://127.0.0.1:8000/_kasrelay/",
    ],
)
async def test_n6_endpoint_create_and_update_refuse_own_targets(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride, upstream_url: str
) -> None:
    override_settings(gateway_public_ips=json.dumps([OWN_IP]))
    created = await client.post("/v1/endpoints", json=_payload(upstream_url), headers=_bearer(seeded))
    assert created.status_code == 422, created.text
    ok = await client.post("/v1/endpoints", json=_payload("https://feeds.example.com/p"), headers=_bearer(seeded))
    assert ok.status_code == 201, ok.text
    patched = await client.patch(
        f"/v1/endpoints/{ok.json()['id']}", json={"upstream_url": upstream_url}, headers=_bearer(seeded)
    )
    assert patched.status_code == 422, patched.text


@pytest.mark.parametrize(
    "upstream_url",
    ["https://api.example.com/_search", "https://example.com/_next/data/b/p.json", "https://api.example.com/%5fx"],
)
async def test_n6_endpoint_api_allows_underscore_paths_on_external_hosts(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride, upstream_url: str
) -> None:
    override_settings(gateway_public_ips=json.dumps([OWN_IP]))
    created = await client.post("/v1/endpoints", json=_payload(upstream_url), headers=_bearer(seeded))
    assert created.status_code == 201, created.text


async def test_n6_endpoint_api_allows_self_feed_and_admin_flagged(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride
) -> None:
    feed = await client.post(
        "/v1/endpoints", json=_payload("http://gateway.test/internal/feeds/kaspa-network"), headers=_bearer(seeded)
    )
    assert feed.status_code == 201, feed.text
    override_settings(upstream_admin_merchant_ids=json.dumps([str(seeded.merchant_id)]))
    flagged = await client.post(
        "/v1/endpoints", json=_payload("https://gw-kasgate.dagvault.io/_gatekeeper/"), headers=_bearer(seeded)
    )
    assert flagged.status_code == 201, flagged.text


# ---------------------------------------------------------------- Round 1 QA L2: own-IP guard at connect time


async def test_guarded_transport_refuses_a_rebinding_hostname_at_connect_time(
    override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request-time check saw a public answer; the connect-time lookup answers with the gateway's own IP."""
    override_settings(gateway_public_ips=json.dumps([OWN_IP]))
    answers = {"rebind.example": OWN_IP, "fine.example": "93.184.216.34"}

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        return [(None, None, None, None, (answers[host], port))]

    monkeypatch.setattr(security, "_getaddrinfo", fake_getaddrinfo)
    async with httpx.AsyncClient(transport=security.GuardedTransport(), follow_redirects=False) as client:
        with pytest.raises(httpx.ConnectError, match="own public IP"):
            await client.get("http://rebind.example/")
    with pytest.raises(security.UpstreamBlockedError, match="own public IP"):
        await security.resolve_public_address("rebind.example", 80)
    assert await security.resolve_public_address("fine.example", 80) == "93.184.216.34"


async def test_only_admin_flagged_calls_may_connect_to_the_own_ip(
    override_settings: SettingsOverride, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = uuid.uuid4()
    override_settings(gateway_public_ips=json.dumps([OWN_IP]), upstream_admin_merchant_ids=json.dumps([str(admin)]))

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        address = OWN_IP if host == "admin.example" else "93.184.216.34"
        return [(None, None, None, None, (address, port))]

    monkeypatch.setattr(security, "_getaddrinfo", fake_getaddrinfo)
    with security.allow_own_ip(True):
        assert await security.resolve_public_address("admin.example", 443) == OWN_IP
    with pytest.raises(security.UpstreamBlockedError):  # the allowance is scoped to the call
        await security.resolve_public_address("admin.example", 443)
    plain = await _prepare_upstream(_request(), _endpoint("https://fine.example/api"), "")
    assert plain.own_ip_allowed is False
    flagged = await _prepare_upstream(_request(), _endpoint("https://admin.example/api", admin), "")
    assert flagged.own_ip_allowed is True
