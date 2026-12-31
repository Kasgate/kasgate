"""MPPScan / MPP OpenAPI discovery on GET /openapi.json, plus the optional 402index verification route."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from kaspa import PrivateKey
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import openapi_discovery
from app.config import get_settings
from app.models import Endpoint, Merchant, PriceCurrency
from tests.conftest import OTHER_ADDRESS, PAYER_ADDRESS, UPSTREAM_SECRET, seed_endpoint

THIRD_ADDRESS = PrivateKey("07" * 32).to_address("testnet").to_string()
FOURTH_ADDRESS = PrivateKey("09" * 32).to_address("testnet").to_string()
UPSTREAM = "https://secret-upstream.example.test/private-path"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    openapi_discovery.clear_discovery_cache()
    yield
    openapi_discovery.clear_discovery_cache()


async def _set_endpoint(maker: async_sessionmaker[AsyncSession], endpoint_id: uuid.UUID, **values: Any) -> None:
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.id == endpoint_id).values(**values))
        await session.commit()


async def _set_merchant(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, **values: Any) -> None:
    async with maker() as session:
        await session.execute(update(Merchant).where(Merchant.id == merchant_id).values(**values))
        await session.commit()


async def _doc(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/openapi.json")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    doc: dict[str, Any] = response.json()
    return doc


def _paid_paths(doc: dict[str, Any]) -> list[str]:
    return sorted(p for p in doc["paths"] if p.startswith("/p/"))


def _assert_paid_operation(op: dict[str, Any]) -> None:
    info = op["x-payment-info"]
    assert info["offers"], info
    for offer in info["offers"]:
        assert offer["method"] == "kaspa"
        assert offer["intent"] in {"charge", "session"}
        assert offer["currency"] == "KAS"
        assert offer["amount"] is None or (offer["amount"].isdigit() and not offer["amount"].startswith("0"))
    assert info["price"]["mode"] in {"fixed", "dynamic"}
    assert any("mpp" in p for p in info["protocols"])
    assert "402" in op["responses"]
    assert "WWW-Authenticate" in op["responses"]["402"]["headers"]
    assert "PAYMENT-REQUIRED" in op["responses"]["402"]["headers"]
    assert "Payment-Receipt" in op["responses"]["200"]["headers"]


async def test_openapi_contact_servers_and_service_info(client: httpx.AsyncClient) -> None:
    doc = await _doc(client)
    assert doc["openapi"].startswith("3.")
    assert doc["info"]["contact"] == {
        "name": "KasGate Support",
        "email": "support@kasgate.app",
        "url": "https://kasgate.app/docs/mpp",
    }
    assert doc["servers"] == [
        {"url": "https://gw-testnet.kasgate.app", "description": "KasGate Gateway (Kaspa Testnet-10)"}
    ]
    assert doc["x-service-info"]["docs"]["homepage"] == "https://kasgate.app"
    assert "/healthz" in doc["paths"]


def _settings(network: str, base: str) -> Any:
    return get_settings().model_copy(update={"kaspa_network": network, "public_base_url": base})


async def test_mainnet_and_configured_servers() -> None:
    assert openapi_discovery.discovery_server(_settings("kaspa:mainnet", "http://gateway.test"))["url"] == (
        "https://gw.kasgate.app"
    )
    assert openapi_discovery.discovery_server(_settings("kaspa:testnet-10", "http://localhost:8000"))["url"] == (
        "https://gw-testnet.kasgate.app"
    )
    assert (
        openapi_discovery.discovery_server(_settings("kaspa:testnet-10", "https://gw-testnet.kasgate.app"))["url"]
        == "https://gw-testnet.kasgate.app"
    )
    server = openapi_discovery.discovery_server(_settings("kaspa:mainnet", "https://gw.kasgate.app"))
    assert server == {"url": "https://gw.kasgate.app", "description": "KasGate Gateway (Kaspa Mainnet)"}


async def test_listed_endpoints_are_paid_operations(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="kas-price", methods=["GET"], upstream_url=UPSTREAM, price_sompi=60_000_000)
    await seed_endpoint(
        sessionmaker, slug="multi", methods=["GET", "POST"], price_sompi=60_000_000, address=PAYER_ADDRESS
    )
    doc = await _doc(client)
    assert "/p/kas-price" in doc["paths"]
    assert set(doc["paths"]["/p/kas-price"]) == {"get"}
    op = doc["paths"]["/p/kas-price"]["get"]
    _assert_paid_operation(op)
    info = op["x-payment-info"]
    assert [o["intent"] for o in info["offers"]] == ["charge", "session"]
    assert all(o["amount"] == "60000000" for o in info["offers"])
    assert info["price"] == {"mode": "fixed", "currency": "KAS", "amount": "0.6"}
    assert set(doc["paths"]["/p/multi"]) == {"get", "post"}
    assert "requestBody" in doc["paths"]["/p/multi"]["post"]
    directory = (await client.get("/v1/directory")).json()
    listed = {f"/p/{e['slug']}" for e in directory["endpoints"]}
    assert listed <= set(_paid_paths(doc))


async def test_usd_and_prepaid_only_offers(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(
        sessionmaker,
        slug="usd-feed",
        methods=["GET"],
        price_currency=PriceCurrency.USD,
        price_usd_micros=10_000,
        address=PAYER_ADDRESS,
    )
    await seed_endpoint(sessionmaker, slug="prepaid-feed", methods=["GET"], prepaid_only=True, price_sompi=60_000_000)
    doc = await _doc(client)
    usd = doc["paths"]["/p/usd-feed"]["get"]["x-payment-info"]
    _assert_paid_operation(doc["paths"]["/p/usd-feed"]["get"])
    assert all(o["amount"] is None for o in usd["offers"])
    assert usd["price"] == {"mode": "dynamic", "currency": "KAS"}
    prepaid = doc["paths"]["/p/prepaid-feed"]["get"]["x-payment-info"]
    assert [o["intent"] for o in prepaid["offers"]] == ["session"]


async def test_gatekeeper_subpaths_only_when_listed(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    seed = await seed_endpoint(sessionmaker, slug="gatekeeper", methods=["GET", "POST"])
    doc = await _doc(client)
    for path in (
        "/p/gatekeeper",
        "/p/gatekeeper/l1/network",
        "/p/gatekeeper/l1/fees",
        "/p/gatekeeper/l1/address/{address}",
        "/p/gatekeeper/l1/tx/{tx_id}",
        "/p/gatekeeper/route",
    ):
        assert path in doc["paths"], path
        for op in doc["paths"][path].values():
            _assert_paid_operation(op)
    assert doc["paths"]["/p/gatekeeper/l1/address/{address}"]["get"]["parameters"][0]["name"] == "address"
    assert set(doc["paths"]["/p/gatekeeper/route"]) == {"post"}

    await _set_endpoint(sessionmaker, seed.endpoint_id, is_public_listed=False)
    openapi_discovery.clear_discovery_cache()
    doc = await _doc(client)
    assert not [p for p in _paid_paths(doc) if p.startswith("/p/gatekeeper")]


async def test_hidden_endpoints_and_secrets_are_excluded(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(
        sessionmaker, slug="visible-one", upstream_url=UPSTREAM, headers={"Authorization": UPSTREAM_SECRET}
    )
    unlisted = await seed_endpoint(sessionmaker, slug="unlisted-one", upstream_url=UPSTREAM, address=PAYER_ADDRESS)
    await _set_endpoint(sessionmaker, unlisted.endpoint_id, is_public_listed=False)
    inactive = await seed_endpoint(sessionmaker, slug="inactive-one", upstream_url=UPSTREAM, address=OTHER_ADDRESS)
    await _set_endpoint(sessionmaker, inactive.endpoint_id, is_active=False)
    suspended = await seed_endpoint(sessionmaker, slug="suspended-one", upstream_url=UPSTREAM, address=THIRD_ADDRESS)
    await _set_merchant(sessionmaker, suspended.merchant_id, is_active=False)
    no_address = await seed_endpoint(sessionmaker, slug="no-address-one", upstream_url=UPSTREAM, address=FOURTH_ADDRESS)
    await _set_merchant(sessionmaker, no_address.merchant_id, kaspa_address=None)

    doc = await _doc(client)
    paths = _paid_paths(doc)
    assert "/p/visible-one" in paths
    for slug in ("unlisted-one", "inactive-one", "suspended-one", "no-address-one"):
        assert f"/p/{slug}" not in paths
    directory = (await client.get("/v1/directory")).json()
    assert {f"/p/{e['slug']}" for e in directory["endpoints"]} == set(paths)
    text = (await client.get("/openapi.json")).text
    assert "secret-upstream" not in text
    assert "upstream-secret-token" not in text
    assert PAYER_ADDRESS not in text
    assert UPSTREAM_SECRET not in text


async def test_cache_ttl_and_refresh(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_endpoint(sessionmaker, slug="cached-one")
    doc = await _doc(client)
    assert "/p/cached-one" in doc["paths"]
    await seed_endpoint(sessionmaker, slug="cached-two", address=PAYER_ADDRESS)
    doc = await _doc(client)
    assert "/p/cached-two" not in doc["paths"]  # still cached
    clock = {"now": openapi_discovery.time.monotonic() + openapi_discovery.DISCOVERY_CACHE_TTL_SECONDS + 1}
    monkeypatch.setattr(openapi_discovery.time, "monotonic", lambda: clock["now"])
    doc = await _doc(client)
    assert "/p/cached-two" in doc["paths"]


async def test_database_unavailable_falls_back(
    client: httpx.AsyncClient, app: FastAPI, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="fallback-one")

    def broken() -> Any:
        raise RuntimeError("database down")

    from app.deps import get_sessionmaker

    app.dependency_overrides[get_sessionmaker] = broken
    try:
        response = await client.get("/openapi.json")
        assert response.status_code == 200
        doc = response.json()
        assert doc["info"]["contact"]["email"] == "support@kasgate.app"
        assert _paid_paths(doc) == []
    finally:
        app.dependency_overrides[get_sessionmaker] = lambda: sessionmaker
    openapi_discovery.clear_discovery_cache()
    assert "/p/fallback-one" in (await _doc(client))["paths"]


async def test_auth_modes_declared_only_in_served_document(client: httpx.AsyncClient, app: FastAPI) -> None:
    doc = await _doc(client)
    assert doc["paths"]["/v1/directory"]["get"]["security"] == []
    assert {"MerchantApiKey": []} in doc["paths"]["/v1/merchants/me"]["get"]["security"]
    assert "security" not in app.openapi()["paths"]["/v1/directory"]["get"]
    assert not [p for p in app.openapi()["paths"] if p.startswith("/p/")]


async def test_no_regression_on_public_routes(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="regress-one")
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/v1/directory")).status_code == 200
    challenge = await client.get("/p/regress-one")
    assert challenge.status_code == 402
    assert "PAYMENT-REQUIRED" in challenge.headers
    assert any(v.startswith("Payment ") for v in challenge.headers.get_list("www-authenticate"))
    assert (await client.get("/v1/openapi.json")).status_code == 200


async def test_index402_verify_unset(client: httpx.AsyncClient) -> None:
    response = await client.get("/.well-known/402index-verify.txt")
    assert response.status_code == 404
    assert response.history == []


async def test_index402_verify_set(client: httpx.AsyncClient, override_settings: Any) -> None:
    override_settings(index402_verify_hash="  abc123-verify-value  ")
    response = await client.get("/.well-known/402index-verify.txt")
    assert response.status_code == 200
    assert response.history == []
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert response.text == "abc123-verify-value"


@pytest.mark.parametrize("value", ["x" * 1025, "abc\ndef", "abc\x00def", "   "])
def test_index402_verify_invalid_values_rejected(value: str) -> None:
    assert openapi_discovery.index402_verify_value(value) is None


async def test_index402_verify_blank_env_is_404(client: httpx.AsyncClient, override_settings: Any) -> None:
    override_settings(index402_verify_hash="   ")
    response = await client.get("/.well-known/402index-verify.txt")
    assert response.status_code == 404


async def test_index402_verify_excluded_from_openapi(
    client: httpx.AsyncClient, app: FastAPI, override_settings: Any
) -> None:
    override_settings(index402_verify_hash="abc123")
    doc = await _doc(client)
    assert "/.well-known/402index-verify.txt" not in doc["paths"]
    assert "/.well-known/402index-verify.txt" not in app.openapi()["paths"]
    assert "/openapi.json" not in doc["paths"]
