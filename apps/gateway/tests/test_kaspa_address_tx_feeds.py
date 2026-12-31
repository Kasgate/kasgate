"""Kaspa address history and count feeds on both networks, with a mocked public API."""

import asyncio
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from kaspa import PrivateKey
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import api_routes, directory_playground, kaspa_address_tx_feeds, openapi_discovery
from app.config import Settings, get_settings
from app.feeds import FEED_AUTH_HEADER
from tests.conftest import Upstream, seed_endpoint
from tests.test_directory_playground_trial import call
from tests.test_kaspa_l1_feeds import FEED_SECRET, _load_reg_script

NETWORKS = {
    "kaspa:mainnet": ("api.kaspa.org", "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5"),
    "kaspa:testnet-10": (
        "api-tn10.kaspa.org",
        "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm",
    ),
}
SLUGS = ("kaspa-address-txs", "kaspa-address-tx-count")
HEADERS = {FEED_AUTH_HEADER: FEED_SECRET}


def configure(monkeypatch: pytest.MonkeyPatch, network: str) -> Settings:
    settings = get_settings().model_copy(update={"kaspa_network": network, "feed_secret": SecretStr(FEED_SECRET)})
    for module in (kaspa_address_tx_feeds, api_routes, directory_playground, openapi_discovery):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr("app.feeds.get_settings", lambda: settings)
    return settings


def transaction(index: int, address: str) -> dict[str, Any]:
    return {
        "transaction_id": f"{index + 1:064x}",
        "block_time": 1_700_000_000_000 - index,
        "is_accepted": True,
        "accepting_block_hash": "ab" * 32,
        "inputs": [{"previous_outpoint_address": address, "previous_outpoint_amount": "300"}],
        "outputs": [
            {"script_public_key_address": address, "amount": 100},
            {"script_public_key_address": None, "amount": 200},
        ],
    }


@pytest.mark.parametrize("network", list(NETWORKS))
async def test_history_is_paginated_on_each_network(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, network: str
) -> None:
    configure(monkeypatch, network)
    host, address = NETWORKS[network]

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json=[transaction(i, address) for i in range(offset, min(offset + limit, 3))])

    upstream.handler = handler
    first = await client.get(
        "/internal/feeds/kaspa-address-txs", params={"address": address, "limit": 2}, headers=HEADERS
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["network"] == network and body["address"] == address
    assert [tx["txid"] for tx in body["transactions"]] == [f"{1:064x}", f"{2:064x}"]
    assert body["transactions"][0]["sent_sompi"] == 300
    assert body["transactions"][0]["received_sompi"] == 100
    assert (body["limit"], body["offset"], body["has_more"], body["next_offset"]) == (2, 0, True, 2)

    request = upstream.requests[-1]
    assert request.url.host == host
    assert request.url.path == f"/addresses/{address}/full-transactions"
    assert request.url.params["limit"] == "3" and request.url.params["offset"] == "0"
    assert FEED_AUTH_HEADER.lower() not in request.headers

    second = await client.get(
        "/internal/feeds/kaspa-address-txs",
        params={"address": address, "limit": 2, "offset": 2},
        headers=HEADERS,
    )
    assert second.status_code == 200, second.text
    assert len(second.json()["transactions"]) == 1
    assert second.json()["has_more"] is False and second.json()["next_offset"] is None

    capped = await client.get(
        "/internal/feeds/kaspa-address-txs",
        params={"address": address, "limit": 50, "offset": 10_000},
        headers=HEADERS,
    )
    assert capped.status_code == 200, capped.text
    upstream.handler = lambda request: httpx.Response(200, json=[transaction(i, address) for i in range(2)])
    capped = await client.get(
        "/internal/feeds/kaspa-address-txs",
        params={"address": address, "limit": 1, "offset": 10_000},
        headers=HEADERS,
    )
    assert capped.json()["has_more"] is True
    assert capped.json()["next_offset"] is None


@pytest.mark.parametrize("network", list(NETWORKS))
async def test_count_uses_network_api(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, network: str
) -> None:
    configure(monkeypatch, network)
    host, address = NETWORKS[network]
    upstream.handler = lambda request: httpx.Response(200, json={"total": 42})
    response = await client.get("/internal/feeds/kaspa-address-tx-count", params={"address": address}, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["transaction_count"] == 42
    assert response.json()["network"] == network
    assert str(upstream.requests[-1].url) == f"https://{host}/addresses/{address}/transactions-count"


@pytest.mark.parametrize("network", list(NETWORKS))
@pytest.mark.parametrize("slug", SLUGS)
async def test_invalid_and_wrong_network_addresses_are_rejected(
    client: httpx.AsyncClient,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    network: str,
    slug: str,
) -> None:
    configure(monkeypatch, network)
    address = NETWORKS[network][1]
    other = next(value[1] for key, value in NETWORKS.items() if key != network)
    checksum = address[:-1] + ("q" if address[-1] != "q" else "p")
    for bad in (other, checksum, address.upper(), " " + address, address.split(":", 1)[1], "../info", ""):
        response = await client.get(f"/internal/feeds/{slug}", params={"address": bad}, headers=HEADERS)
        assert response.status_code == 422, (bad, response.text)
    assert upstream.requests == []


@pytest.mark.parametrize(
    "suffix",
    [
        "limit=0",
        "limit=51",
        "limit=1.5",
        "offset=-1",
        "offset=10001",
        "limit=1&limit=2",
        "url=https://example.com",
    ],
)
async def test_history_pagination_is_bounded(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    configure(monkeypatch, "kaspa:testnet-10")
    address = NETWORKS["kaspa:testnet-10"][1]
    response = await client.get(f"/internal/feeds/kaspa-address-txs?address={address}&{suffix}", headers=HEADERS)
    assert response.status_code == 422, response.text
    assert upstream.requests == []


@pytest.mark.parametrize("slug", SLUGS)
@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("redirect", 502),
        ("missing", 404),
        ("rate", 503),
        ("server", 502),
        ("timeout", 504),
        ("connect", 502),
        ("json", 502),
        ("shape", 502),
        ("large", 502),
    ],
)
async def test_upstream_failures_are_mapped(
    client: httpx.AsyncClient,
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    slug: str,
    kind: str,
    status: int,
) -> None:
    configure(monkeypatch, "kaspa:testnet-10")
    address = NETWORKS["kaspa:testnet-10"][1]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if kind == "redirect":
            return httpx.Response(302, headers={"Location": "https://redirect.example/private"})
        if kind == "missing":
            return httpx.Response(404, text="upstream private detail")
        if kind == "rate":
            return httpx.Response(429, text="upstream private detail")
        if kind == "server":
            return httpx.Response(500, text="upstream private detail")
        if kind == "timeout":
            raise httpx.ReadTimeout("upstream private detail", request=request)
        if kind == "connect":
            raise httpx.ConnectError("upstream private detail", request=request)
        if kind == "json":
            return httpx.Response(200, text="upstream private detail")
        if kind == "large":
            return httpx.Response(200, content=b"x" * (kaspa_address_tx_feeds.MAX_RESPONSE_BYTES + 1))
        return httpx.Response(200, json={"unexpected": "upstream private detail"})

    from app.deps import get_http_client

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
        app.dependency_overrides[get_http_client] = lambda: http
        try:
            response = await client.get(f"/internal/feeds/{slug}", params={"address": address}, headers=HEADERS)
        finally:
            app.dependency_overrides.pop(get_http_client, None)
    assert response.status_code == status, response.text
    assert len(requests) == 1
    assert "upstream private detail" not in response.text
    assert "location" not in response.headers
    assert requests[0].extensions["timeout"]["read"] == kaspa_address_tx_feeds.UPSTREAM_TIMEOUT_SECONDS


@pytest.mark.parametrize("slug", SLUGS)
async def test_total_timeout_and_feed_secret(
    client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, slug: str
) -> None:
    configure(monkeypatch, "kaspa:testnet-10")
    address = NETWORKS["kaspa:testnet-10"][1]
    assert (await client.get(f"/internal/feeds/{slug}", params={"address": address})).status_code == 404

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(10)
        return httpx.Response(200, json={})

    from app.deps import get_http_client

    monkeypatch.setattr(kaspa_address_tx_feeds, "UPSTREAM_TIMEOUT_SECONDS", 0.01)
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
        app.dependency_overrides[get_http_client] = lambda: http
        try:
            response = await client.get(f"/internal/feeds/{slug}", params={"address": address}, headers=HEADERS)
        finally:
            app.dependency_overrides.pop(get_http_client, None)
    assert response.status_code == 504, response.text


@pytest.mark.parametrize("network", list(NETWORKS))
async def test_directory_catalog_and_playground_defaults(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    network: str,
) -> None:
    settings = configure(monkeypatch, network)
    address = NETWORKS[network][1]
    base = settings.public_base_url.rstrip("/")
    registration = _load_reg_script()
    specs = {spec.slug: spec for spec in registration.specs_for_network(network)}
    for slug in SLUGS:
        payload = registration.build_create_payload(specs[slug], gateway_url=base, feed_secret=FEED_SECRET)
        assert payload["price_sompi"] == 60_000_000
        assert payload["category"] == "kaspa"
        assert payload["is_public_listed"] is True
        assert payload["allowed_methods"] == ["GET"]
        index = SLUGS.index(slug)
        await seed_endpoint(
            sessionmaker,
            slug=slug,
            upstream_url=payload["upstream_url"],
            address=PrivateKey(f"{index + 40:02x}" * 32).to_address("testnet").to_string(),
            price_sompi=payload["price_sompi"],
            free_trial_calls=payload["free_trial_calls"],
            methods=["GET"],
        )

    directory = await client.get("/v1/directory")
    assert directory.status_code == 200, directory.text
    entries = {item["slug"]: item for item in directory.json()["endpoints"]}
    forwarded: list[httpx.Request] = []

    def feed(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        directory_playground,
        "build_self_feed_client",
        lambda port, timeout: httpx.AsyncClient(transport=httpx.MockTransport(feed), follow_redirects=False),
    )
    for slug in SLUGS:
        expected = {"address": [address]}
        if slug == "kaspa-address-txs":
            expected.update({"limit": ["10"], "offset": ["0"]})
        catalog = await client.get(f"/v1/catalog/{slug}")
        assert catalog.status_code == 200, catalog.text
        for item in (entries[slug], catalog.json()):
            assert item["price_sompi"] == 60_000_000
            assert parse_qs(urlsplit(item["example_url"]).query) == expected
        assert catalog.json()["input_schema"]["required"] == ["address"]
        trial = await call(client, slug, body={})
        assert trial.status_code == 200, trial.text
        assert parse_qs(forwarded[-1].url.query.decode()) == expected

    listing = await client.get("/v1/catalog")
    assert listing.status_code == 200, listing.text
    assert set(SLUGS) <= {item["slug"] for item in listing.json()["items"]}
