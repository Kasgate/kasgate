"""kasrelay-v1 section B: the kaspa-node role and filter, the node_health job and its three API surfaces."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.node_health import (
    MAX_CONCURRENT_PROBES,
    ORIGIN_SECRET_HEADER,
    backoff_seconds,
    run_node_health_pass,
)
from app.schemas import CatalogPage
from tests.conftest import Seed
from tests.test_api import bearer, endpoint_payload

ORIGIN_SECRET = "origin-secret-value-0123456789abcdef-xyz"
INFO = {"isSynced": True, "virtualDaaScore": 12345, "networkId": "testnet-10"}


class Recorder:
    def __init__(self, handler: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self.active = 0
        self.peak = 0
        self.handler = handler

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if self.handler is not None:
                return await self.handler(request)  # type: ignore[no-any-return]
            return httpx.Response(200, json=INFO)
        finally:
            self.active -= 1

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


async def make_node(client: httpx.AsyncClient, seed: Seed, slug: str, roles: list[str] | None = None, **kw: Any) -> Any:
    response = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug=slug,
            agent_roles=["kaspa-node"] if roles is None else roles,
            upstream_url=f"https://{slug}.node.example.com",
            upstream_headers={ORIGIN_SECRET_HEADER: ORIGIN_SECRET},
            **{"is_public_listed": True, **kw},
        ),
        headers=bearer(seed),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_role_filter_and_unknown_role_422(client: httpx.AsyncClient, seeded: Seed) -> None:
    await make_node(client, seeded, "node-a")
    await make_node(client, seeded, "other-a", roles=["data"])
    for path in ("/v1/catalog", "/.well-known/x402"):
        page = CatalogPage.model_validate((await client.get(path, params={"role": "kaspa-node"})).json())
        assert [i.slug for i in page.items] == ["node-a"]
        assert (await client.get(path, params={"role": "kaspa-nodes"})).status_code == 422
    directory = (await client.get("/v1/directory", params={"role": "kaspa-node"})).json()
    assert [e["slug"] for e in directory["endpoints"]] == ["node-a"]
    assert (await client.get("/v1/directory", params={"role": "nope"})).status_code == 422


async def test_job_probes_only_listed_active_node_endpoints_with_the_secret(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    await make_node(client, seeded, "node-ok")
    await make_node(client, seeded, "node-unlisted", is_public_listed=False)
    await make_node(client, seeded, "not-a-node", roles=["data"])
    rec = Recorder()
    async with rec.client() as probe_client:
        ran = await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1000.0)
    assert ran == 1
    assert [str(r.url) for r in rec.requests] == ["https://node-ok.node.example.com/v1/info"]
    assert rec.requests[0].headers[ORIGIN_SECRET_HEADER] == ORIGIN_SECRET
    assert "payment-signature" not in rec.requests[0].headers


async def test_fields_on_catalog_directory_and_well_known_and_no_secret_leak(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    await make_node(client, seeded, "node-b")
    await make_node(client, seeded, "plain-b", roles=["data"])
    paths = ("/v1/catalog", "/.well-known/x402")

    async def read_all() -> list[dict[str, Any]]:
        await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")
        out = []
        for path in paths:
            out.extend((await client.get(path)).json()["items"])
        out.extend((await client.get("/v1/directory")).json()["endpoints"])
        return out

    for item in await read_all():  # before the first check: all null on node entries, absent elsewhere
        if item["slug"] == "node-b":
            assert item["node_health"] == {
                "is_synced": None,
                "latency_ms": None,
                "uptime_24h": None,
                "last_checked_at": None,
            }
        else:
            assert item["node_health"] is None
    rec = Recorder()
    async with rec.client() as probe_client:
        await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1_700_000_000.0)
    items = await read_all()
    assert len(items) == 9  # seeded + node + plain on three surfaces
    for item in items:
        if item["slug"] == "node-b":
            health = item["node_health"]
            assert health["is_synced"] is True
            assert isinstance(health["latency_ms"], int)
            assert health["uptime_24h"] == 1.0
            assert health["last_checked_at"].startswith("2023-11-14T22:13:20")
        else:
            assert item["node_health"] is None
    blob = json.dumps(items) + (await client.get("/v1/catalog/node-b")).text
    assert ORIGIN_SECRET not in blob


async def test_failure_semantics_uptime_and_no_secret_in_logs(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await make_node(client, seeded, "node-c")
    outcomes = iter([200, 500, "boom", "badjson"])

    async def handler(request: httpx.Request) -> httpx.Response:
        outcome = next(outcomes)
        if outcome == "boom":
            raise httpx.ConnectError(f"cannot reach {request.headers[ORIGIN_SECRET_HEADER]}")
        if outcome == "badjson":
            return httpx.Response(200, content=b"not json")
        return httpx.Response(outcome, json=INFO)  # type: ignore[arg-type]

    rec = Recorder(handler)
    caplog.set_level("DEBUG")
    now = 1_700_000_000.0
    async with rec.client() as probe_client:
        for step in range(4):
            await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=now)
            now += 700  # always past the capped backoff so every pass probes
            await redis.delete("kasgate:catalog:v4")
            item = (await client.get("/v1/catalog/node-c")).json()["node_health"]
            if step == 0:
                assert item["is_synced"] is True
            else:
                assert item["is_synced"] is None
                assert item["latency_ms"] is None
                assert item["last_checked_at"] is not None
            assert item["uptime_24h"] == pytest.approx(1 / (step + 1))
    assert ORIGIN_SECRET not in caplog.text


def test_backoff_doubles_and_caps_at_ten_minutes() -> None:
    assert [backoff_seconds(n, 60) for n in range(0, 8)] == [60, 60, 120, 240, 480, 600, 600, 600]


async def test_failing_endpoint_is_not_probed_again_until_backoff_elapses(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    await make_node(client, seeded, "node-d")

    async def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    rec = Recorder(down)
    async with rec.client() as probe_client:
        t = 5000.0
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t) == 1  # 1st fail: 60 s
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t + 59) == 0
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t + 60) == 1  # 2nd: 120 s
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t + 179) == 0
        assert (
            await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t + 180) == 1
        )  # 3rd: 240 s
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t + 419) == 0


async def test_success_resets_backoff(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    await make_node(client, seeded, "node-e")
    codes = iter([503, 503, 200])

    async def handler(request: httpx.Request) -> httpx.Response:
        code = next(codes)
        return httpx.Response(code, json=INFO)

    async with Recorder(handler).client() as probe_client:
        for t in (0.0, 60.0, 180.0):
            await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=t)
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=239.0) == 0
        codes = iter([200])
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=240.0) == 1


async def test_probe_concurrency_is_capped_at_ten(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    for i in range(14):
        await make_node(client, seeded, f"node-n{i}")

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=INFO)

    rec = Recorder(slow)
    async with rec.client() as probe_client:
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1.0) == 14
    assert rec.peak == MAX_CONCURRENT_PROBES


async def test_node_health_on_merchant_endpoint_reads(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    node = await make_node(client, seeded, "node-e")
    await make_node(client, seeded, "plain-e", roles=["data"])

    async def mine() -> dict[str, Any]:
        listed = (await client.get("/v1/endpoints", headers=bearer(seeded))).json()
        return {item["slug"]: item for item in listed}

    before = await mine()
    assert before["node-e"]["node_health"] == {
        "is_synced": None,
        "latency_ms": None,
        "uptime_24h": None,
        "last_checked_at": None,
    }
    assert before["plain-e"]["node_health"] is None
    assert before[seeded.slug]["node_health"] is None
    rec = Recorder()
    async with rec.client() as probe_client:
        await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1_700_000_000.0)
    health = (await mine())["node-e"]["node_health"]
    assert (health["is_synced"], health["uptime_24h"]) == (True, 1.0)
    assert health["last_checked_at"].startswith("2023-11-14T22:13:20")
    single = (await client.get(f"/v1/endpoints/{node['id']}", headers=bearer(seeded))).json()
    assert single["node_health"] == health
    catalog = await client.get("/v1/catalog/node-e")
    assert catalog.json()["node_health"] == health
    assert ORIGIN_SECRET not in json.dumps(await mine())


# ---------------------------------------------------------------- Wave 3 hotfix: N6 own-IP guard on the node probe

OWN_IP = "51.79.172.254"


class _ConnectTimeGuardedMock(httpx.AsyncBaseTransport):
    """MockTransport fronted by the real connect-time own-IP decision of GuardedTransport.

    GuardedTransport calls `security.resolve_public_address` on the host right before opening the socket; this does the
    same (with DNS faked to OWN_IP) and turns a refusal into the httpx.ConnectError the real backend raises.
    """

    def __init__(self, inner: httpx.MockTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from app import security

        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            await security.resolve_public_address(request.url.host, port)
        except security.UpstreamBlockedError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return await self.inner.handle_async_request(request)


async def _seed_own_ip_node(sessionmaker: async_sessionmaker[AsyncSession], seed: Seed, slug: str) -> None:
    """A listed kaspa-node endpoint stored as http://<own ip>/_kasrelay (as the admin-flagged KasRelay is)."""
    from app.models import Endpoint
    from app.security import encrypt_headers

    async with sessionmaker() as session:
        template = await session.get(Endpoint, seed.endpoint_id)
        assert template is not None
        session.add(
            Endpoint(
                merchant_id=seed.merchant_id,
                slug=slug,
                name="KasRelay node",
                upstream_url=f"http://{OWN_IP}/_kasrelay",
                upstream_headers_encrypted=encrypt_headers({ORIGIN_SECRET_HEADER: ORIGIN_SECRET}),
                price_sompi=template.price_sompi,
                allowed_methods=["GET"],
                is_active=True,
                is_public_listed=True,
                agent_roles=["kaspa-node"],
            )
        )
        await session.commit()


async def _probe_own_ip_node(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: Any,
    *,
    admin: bool,
    slug: str,
) -> tuple[dict[str, Any], list[str]]:
    from app import security

    settings: dict[str, Any] = {"gateway_public_ips": json.dumps([OWN_IP])}
    if admin:
        settings["upstream_admin_merchant_ids"] = json.dumps([str(seeded.merchant_id)])
    override_settings(**settings)

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        return [(None, None, None, None, (OWN_IP if host == OWN_IP else "93.184.216.34", port))]

    monkeypatch.setattr(security, "_getaddrinfo", fake_getaddrinfo)
    await _seed_own_ip_node(sessionmaker, seeded, slug)
    rec = Recorder()
    async with httpx.AsyncClient(transport=_ConnectTimeGuardedMock(httpx.MockTransport(rec))) as probe_client:
        assert await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1_700_000_000.0) == 1
    await redis.delete("kasgate:catalog:v4")
    health = (await client.get(f"/v1/catalog/{slug}")).json()["node_health"]
    return health, [str(r.url) for r in rec.requests]


async def test_admin_flagged_merchant_own_ip_node_probe_succeeds(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: Any,
) -> None:
    health, seen = await _probe_own_ip_node(
        client, seeded, sessionmaker, redis, monkeypatch, override_settings, admin=True, slug="kaspa-node-tn10-smoke"
    )
    assert seen == [f"http://{OWN_IP}/_kasrelay/v1/info"]
    assert health["is_synced"] is True
    assert isinstance(health["latency_ms"], int)


async def test_non_admin_merchant_own_ip_node_probe_stays_blocked(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: Any,
) -> None:
    health, seen = await _probe_own_ip_node(
        client, seeded, sessionmaker, redis, monkeypatch, override_settings, admin=False, slug="node-own-ip-plain"
    )
    assert seen == []  # refused at connect time, the origin was never reached
    assert health["is_synced"] is None
    assert health["latency_ms"] is None
    assert health["last_checked_at"] is not None
