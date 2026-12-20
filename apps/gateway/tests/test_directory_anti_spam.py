"""Anti-spam guardrails for permissionless public self-listing: settled-payment gate, upstream SSRF + live check,
per-seller listing cap, and settled-activity ordering of GET /v1/catalog.

The shared conftest turns the guardrails off so older suites keep publishing freely; every test here turns the
production defaults back on explicitly.
"""

from __future__ import annotations

import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import security
from app.config import Settings, get_settings
from app.models import Settlement, SettlementStatus
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, PAYER_ADDRESS, PRICE_SOMPI, TREASURY, Seed, Upstream
from tests.test_api import add_settlement, bearer, endpoint_payload

PUBLIC_IP = "8.8.8.8"


@pytest.fixture
def guardrails(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "public_listing_min_settled_payments", 1)
    monkeypatch.setattr(settings, "public_listing_max_per_seller", 5)
    monkeypatch.setattr(settings, "public_listing_health_check_enabled", True)


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Offline resolver: every name resolves to a public IP unless the table says otherwise."""
    table: dict[str, list[str]] = {}

    async def getaddrinfo(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
        addresses = table.get(host, [PUBLIC_IP])
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(security, "_getaddrinfo", getaddrinfo)
    return table


async def settle(maker: async_sessionmaker[AsyncSession], seed: Seed, count: int = 1) -> None:
    base = datetime.now(UTC) - timedelta(hours=1)
    for _ in range(count):
        await add_settlement(maker, seed, tx=uuid.uuid4().hex + uuid.uuid4().hex, at=base)


async def publish(client: httpx.AsyncClient, seed: Seed, slug: str, **overrides: Any) -> httpx.Response:
    return await client.post(
        "/v1/endpoints", json=endpoint_payload(slug=slug, is_public_listed=True, **overrides), headers=bearer(seed)
    )


def code(response: httpx.Response) -> str:
    detail = response.json()["detail"]
    assert isinstance(detail, dict), response.text
    return str(detail["error_code"])


async def catalog_slugs(client: httpx.AsyncClient, redis: Any) -> list[str]:
    await redis.delete("kasgate:catalog:v4")
    response = await client.get("/v1/catalog", params={"limit": 200})
    assert response.status_code == 200
    return [item["slug"] for item in response.json()["items"]]


# ---------------------------------------------------------------- defaults


def test_settings_defaults_keep_permissionless_listing_with_guardrails() -> None:
    fields = Settings.model_fields
    assert fields["allow_public_self_listing"].default is True
    assert fields["public_listing_min_settled_payments"].default == 1
    assert fields["public_listing_health_check_enabled"].default is True
    assert fields["public_listing_health_check_timeout_seconds"].default == 5.0
    assert fields["public_listing_max_per_seller"].default == 5


# ---------------------------------------------------------------- 1. settled-payment gate


async def test_public_listing_requires_a_settled_payment(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    denied = await publish(client, seeded, "gate-new")
    assert denied.status_code == 403, denied.text
    assert code(denied) == "public_listing_settled_payment_required"

    unlisted = await client.post("/v1/endpoints", json=endpoint_payload(slug="gate-private"), headers=bearer(seeded))
    assert unlisted.status_code == 201, unlisted.text
    flip = await client.patch(
        f"/v1/endpoints/{unlisted.json()['id']}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert flip.status_code == 403 and code(flip) == "public_listing_settled_payment_required"

    await settle(sessionmaker, seeded)
    allowed = await publish(client, seeded, "gate-new")
    assert allowed.status_code == 201, allowed.text
    flip = await client.patch(
        f"/v1/endpoints/{unlisted.json()['id']}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert flip.status_code == 200 and flip.json()["is_public_listed"] is True


async def test_pending_settlement_does_not_open_the_gate(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    async with sessionmaker() as session:
        session.add(
            Settlement(
                tx_id=uuid.uuid4().hex + uuid.uuid4().hex,
                endpoint_id=seeded.endpoint_id,
                merchant_id=seeded.merchant_id,
                network="kaspa:testnet-10",
                payer_address=PAYER_ADDRESS,
                merchant_address=MERCHANT_ADDRESS,
                treasury_address=TREASURY,
                amount_sompi=PRICE_SOMPI,
                merchant_amount_sompi=PRICE_SOMPI - 30_000_000,
                fee_amount_sompi=30_000_000,
                status=SettlementStatus.PENDING,
                request_method="GET",
                request_path="/p/weather",
                payment_nonce=uuid.uuid4().hex,
            )
        )
        await session.commit()
    denied = await publish(client, seeded, "gate-pending")
    assert denied.status_code == 403 and code(denied) == "public_listing_settled_payment_required"


async def test_gate_can_be_disabled_and_admin_merchants_are_exempt(
    client: httpx.AsyncClient,
    seeded: Seed,
    monkeypatch: pytest.MonkeyPatch,
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    monkeypatch.setattr(get_settings(), "upstream_admin_merchant_ids", [seeded.merchant_id])
    assert (await publish(client, seeded, "gate-admin")).status_code == 201
    monkeypatch.setattr(get_settings(), "upstream_admin_merchant_ids", [])
    monkeypatch.setattr(get_settings(), "public_listing_min_settled_payments", 0)
    assert (await publish(client, seeded, "gate-off")).status_code == 201


# ---------------------------------------------------------------- 2. SSRF + live upstream check


@pytest.mark.parametrize(
    "host",
    ["10.0.0.5.nip.io", "localtest.me", "169-254-169-254.nip.io", "metadata.example.com", "ula.example.com"],
)
async def test_public_listing_refuses_hosts_resolving_to_non_public_addresses(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    guardrails: None,
    dns: dict[str, list[str]],
    host: str,
) -> None:
    dns.update(
        {
            "10.0.0.5.nip.io": ["10.0.0.5"],
            "localtest.me": ["127.0.0.1"],
            "169-254-169-254.nip.io": ["169.254.169.254"],
            "metadata.example.com": [PUBLIC_IP, "169.254.169.254"],
            "ula.example.com": ["fd00::1"],
        }
    )
    await settle(sessionmaker, seeded)
    denied = await publish(client, seeded, "ssrf-host", upstream_url=f"https://{host}/api")
    assert denied.status_code == 422, denied.text
    assert code(denied) == "public_listing_upstream_not_public"


@pytest.mark.parametrize("url", ["https://127.0.0.1/x", "http://169.254.169.254/", "https://svc.internal/x"])
async def test_literal_private_targets_are_still_rejected_by_schema(
    client: httpx.AsyncClient, seeded: Seed, guardrails: None, url: str
) -> None:
    denied = await publish(client, seeded, "ssrf-literal", upstream_url=url)
    assert denied.status_code == 422, denied.text


async def test_unresolvable_upstream_fails_closed(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    dns["gone.example.com"] = []
    await settle(sessionmaker, seeded)
    denied = await publish(client, seeded, "dns-gone", upstream_url="https://gone.example.com/x")
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_not_public"


@pytest.mark.parametrize("status_code", [200, 301, 401, 402, 403, 404, 405])
async def test_live_upstream_answers_below_500_are_accepted(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    guardrails: None,
    dns: dict[str, list[str]],
    status_code: int,
) -> None:
    await settle(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(status_code)
    created = await publish(client, seeded, f"live-{status_code}")
    assert created.status_code == 201, created.text
    assert upstream.requests and upstream.requests[-1].method == "GET"


@pytest.mark.parametrize("status_code", [500, 502, 503])
async def test_upstream_5xx_fails_the_live_check(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    guardrails: None,
    dns: dict[str, list[str]],
    status_code: int,
) -> None:
    await settle(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(status_code)
    denied = await publish(client, seeded, f"down-{status_code}")
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_unreachable"


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
async def test_connection_errors_and_timeouts_fail_the_live_check(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    guardrails: None,
    dns: dict[str, list[str]],
    error: Exception,
) -> None:
    await settle(sessionmaker, seeded)

    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    upstream.handler = handler
    denied = await publish(client, seeded, "unreachable")
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_unreachable"


async def test_redirect_to_private_target_is_refused_and_never_followed(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    await settle(sessionmaker, seeded)
    upstream.handler = lambda request: httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
    denied = await publish(client, seeded, "redir-private")
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_not_public"
    assert len(upstream.requests) == 1

    dns["rebind.example.com"] = ["10.1.2.3"]
    upstream.handler = lambda request: httpx.Response(301, headers={"Location": "https://rebind.example.com/"})
    denied = await publish(client, seeded, "redir-rebind")
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_not_public"

    upstream.handler = lambda request: httpx.Response(302, headers={"Location": "https://other.example.com/"})
    assert (await publish(client, seeded, "redir-public")).status_code == 201


async def test_changing_upstream_of_public_listing_rechecks_it(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    await settle(sessionmaker, seeded)
    created = await publish(client, seeded, "recheck")
    assert created.status_code == 201
    dns["internal.example.com"] = ["192.168.1.10"]
    denied = await client.patch(
        f"/v1/endpoints/{created.json()['id']}",
        json={"upstream_url": "https://internal.example.com/x"},
        headers=bearer(seeded),
    )
    assert denied.status_code == 422 and code(denied) == "public_listing_upstream_not_public"


async def test_health_check_disabled_skips_probe_but_not_static_rules(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    guardrails: None,
) -> None:
    await settle(sessionmaker, seeded)
    monkeypatch.setattr(get_settings(), "public_listing_health_check_enabled", False)
    upstream.handler = lambda request: httpx.Response(503)
    assert (await publish(client, seeded, "probe-off")).status_code == 201
    assert upstream.requests == []
    denied = await publish(client, seeded, "probe-off-local", upstream_url="https://printer.local/x")
    assert denied.status_code == 422


# ---------------------------------------------------------------- 3. per-seller cap


async def test_seller_is_capped_at_five_active_public_listings(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    guardrails: None,
    dns: dict[str, list[str]],
) -> None:
    await settle(sessionmaker, seeded)
    # The seeded "weather" endpoint is already public: 1 of 5.
    for i in range(4):
        assert (await publish(client, seeded, f"cap-{i}")).status_code == 201
    denied = await publish(client, seeded, "cap-sixth")
    assert denied.status_code == 403 and code(denied) == "public_listing_limit_reached"

    private = await client.post("/v1/endpoints", json=endpoint_payload(slug="cap-private"), headers=bearer(seeded))
    assert private.status_code == 201
    flip = await client.patch(
        f"/v1/endpoints/{private.json()['id']}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert flip.status_code == 403 and code(flip) == "public_listing_limit_reached"

    # Editing an already-public listing is not blocked by the cap.
    edit = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"name": "Weather v2"}, headers=bearer(seeded)
    )
    assert edit.status_code == 200, edit.text
    same = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert same.status_code == 200, same.text

    # Unlisting frees a slot; inactive public listings do not count.
    unlist = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"is_public_listed": False}, headers=bearer(seeded)
    )
    assert unlist.status_code == 200
    assert flip.status_code == 403
    flip = await client.patch(
        f"/v1/endpoints/{private.json()['id']}", json={"is_public_listed": True}, headers=bearer(seeded)
    )
    assert flip.status_code == 200, flip.text


# ---------------------------------------------------------------- 4. catalog ordering


async def test_catalog_orders_by_settled_count_then_volume(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    from tests.conftest import seed_endpoint

    busy = await seed_endpoint(sessionmaker, slug="busy-seller", address=PAYER_ADDRESS)
    mid = await seed_endpoint(sessionmaker, slug="mid-seller", address=OTHER_ADDRESS)
    # seeded "weather" has no settled payments and is the oldest listing.
    await settle(sessionmaker, busy, 3)
    await settle(sessionmaker, mid, 1)
    assert await catalog_slugs(client, redis) == ["busy-seller", "mid-seller", "weather"]

    page1 = await client.get("/v1/catalog", params={"limit": 2})
    assert [i["slug"] for i in page1.json()["items"]] == ["busy-seller", "mid-seller"]
    page2 = await client.get("/v1/catalog", params={"limit": 2, "cursor": page1.json()["next_cursor"]})
    assert [i["slug"] for i in page2.json()["items"]] == ["weather"]
    filtered = await client.get("/v1/catalog", params={"q": "seller"})
    assert [i["slug"] for i in filtered.json()["items"]] == ["busy-seller", "mid-seller"]


async def test_import_public_listings_respect_gate(
    client: httpx.AsyncClient, seeded: Seed, guardrails: None, dns: dict[str, list[str]]
) -> None:
    from tests.test_openapi_import import body

    response = await client.post(
        "/v1/endpoints/import",
        json=body("create", is_public_listed=True, selections=[{"method": "GET", "path": "/pets"}]),
        headers=bearer(seeded),
    )
    assert response.status_code == 403, response.text
    assert code(response) == "public_listing_settled_payment_required"
