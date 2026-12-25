"""Spec and protocol conformance sweep: public CORS, OpenAPI hygiene, merchants filters, llms.txt, pay_to_mode,
robots.txt."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import api_routes, openapi_discovery, openapi_spec
from app.config import Settings, get_settings
from app.models import Endpoint
from app.public_cors import PUBLIC_EXPOSE_HEADERS, public_cors_methods
from tests.conftest import OTHER_ADDRESS, Seed, seed_endpoint
from tests.test_openapi_contract import CANONICAL, STATIC_COPY

EVIL = "https://evil.example"
PREFLIGHT = {
    "Origin": EVIL,
    "Access-Control-Request-Method": "GET",
    "Access-Control-Request-Headers": "payment-signature, x-kasgate-agent-key",
}
PUBLIC_PATHS = [
    "/p/weather",
    "/p/weather/forecast",
    "/v1/directory",
    "/v1/directory/weather/playground-trial",
    "/v1/catalog",
    "/v1/catalog/weather",
    "/.well-known/x402",
    "/v1/merchants",
    "/llms.txt",
    "/v1/openapi.json",
    "/v1/openapi.yaml",
    "/v1/pay/config",
    "/health",
    "/healthz",
    "/robots.txt",
]
LOCKED_PATHS = [
    "/api/l1-webhooks/subscriptions",
    "/api/agent-budgets/keys",
    "/api/merchant/showcase",
    "/v1/merchants/me",
    "/v1/merchants/me/endpoints",
    "/v1/endpoints",
    "/v1/pay/orders",
    "/v1/pay/sessions",
    "/v1/merchants/",
]


def _assert_public(headers: httpx.Headers, where: str) -> None:
    assert headers.get("access-control-allow-origin") == "*", (where, dict(headers))
    assert "access-control-allow-credentials" not in headers, where
    expose = headers.get("access-control-expose-headers", "")
    for name in ("PAYMENT-REQUIRED", "PAYMENT-RESPONSE", "WWW-Authenticate"):
        assert name in expose, (where, expose)
    exposed = {h.strip().lower() for h in expose.split(",")}
    assert {h.strip().lower() for h in PUBLIC_EXPOSE_HEADERS.split(",")} <= exposed, (where, expose)


# ---------------------------------------------------------------- 1. public CORS


@pytest.mark.parametrize("path", PUBLIC_PATHS)
async def test_public_routes_answer_preflight_with_wildcard_cors(client: httpx.AsyncClient, path: str) -> None:
    response = await client.options(path, headers=PREFLIGHT)
    assert response.status_code == 200, (path, response.status_code, response.text)
    _assert_public(response.headers, path)
    allow_headers = response.headers["access-control-allow-headers"]
    for name in (
        "PAYMENT-SIGNATURE",
        "X-KasGate-Prepaid",
        "X-KasGate-Agent-Key",
        "X-KasGate-Trial",
        "X-KasGate-Max-Price",
        "Authorization",
        "Content-Type",
    ):
        assert name in allow_headers, (path, allow_headers)
    assert "OPTIONS" in response.headers["access-control-allow-methods"]


@pytest.mark.parametrize("path", PUBLIC_PATHS)
async def test_public_routes_expose_payment_headers_on_responses(
    client: httpx.AsyncClient, seeded: Seed, path: str
) -> None:
    response = await client.get(path, headers={"Origin": EVIL})
    _assert_public(response.headers, path)


async def test_paid_proxy_402_carries_wildcard_cors(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get(f"/p/{seeded.slug}", headers={"Origin": EVIL})
    assert response.status_code == 402
    _assert_public(response.headers, "402")
    assert "payment-required" in response.headers


async def test_public_cors_never_pairs_credentials_with_wildcard(client: httpx.AsyncClient, seeded: Seed) -> None:
    # Even an allow-listed origin gets plain "*" (no credentials) on public routes.
    response = await client.get("/v1/catalog", headers={"Origin": "http://localhost:3000"})
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize("path", LOCKED_PATHS)
async def test_authenticated_routes_stay_origin_locked(client: httpx.AsyncClient, path: str) -> None:
    for method in ("GET", "POST"):
        response = await client.request(method, path, headers={"Origin": EVIL})
        assert response.headers.get("access-control-allow-origin") != "*", (method, path, dict(response.headers))
    preflight = await client.options(path, headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"})
    assert preflight.headers.get("access-control-allow-origin") != "*", (path, dict(preflight.headers))
    assert preflight.status_code != 200 or "access-control-allow-origin" not in preflight.headers


async def test_allowed_origin_on_locked_route_keeps_its_own_origin(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/endpoints", headers={"Origin": "http://localhost:3000"})
    assert response.headers.get("access-control-allow-origin") in (None, "http://localhost:3000")


@pytest.mark.parametrize(
    "path",
    [
        "/v1/merchants/me",
        "/v1/merchants/",
        "/v1/merchants/../api/agent-budgets/keys",
        "/v1/merchants/..",
        "/v1/pay/config/../orders",
        "/v1/pay/orders",
        "/v1/pay/config/",
        "/api/l1-webhooks/subscriptions",
        "/v1/directory/weather",
        "/v1/directory/weather/playground-trial/extra",
        "//v1/merchants",
        "/v1//merchants",
        "/.well-known/",
        "/p/",
        "/v1/merchants%2Fme",
        "/v1/merchants\\me",
    ],
)
def test_cors_allowlist_rejects_private_and_unnormalized_paths(path: str) -> None:
    assert public_cors_methods(path) is None, path


@pytest.mark.parametrize("path", PUBLIC_PATHS)
def test_cors_allowlist_accepts_public_paths(path: str) -> None:
    assert public_cors_methods(path) is not None, path


# ---------------------------------------------------------------- 2. OpenAPI leak scrub

BOT_POSSESSIVE = re.compile(r"\b0[0-5]'{1,2}s\b")


def test_openapi_files_identical_and_free_of_bot_references() -> None:
    canonical = CANONICAL.read_bytes()
    assert canonical == STATIC_COPY.read_bytes()
    text = canonical.decode("utf-8")
    assert not re.search(r"\b0[1-9]['\u2019]s\b", text)
    for leak in ("02's", "01's", "03's", "04's", "05's", "ChangeNOW", "Changelly", "dagvault"):
        assert leak.lower() not in text.lower(), leak
    assert not re.search(r"\b(KA|PE)-\d+", text)
    assert not re.search(BOT_POSSESSIVE, text)


def _assert_no_bot_possessive(raw: str, parsed: object, where: str) -> None:
    assert not BOT_POSSESSIVE.search(raw), where
    dumped = json.dumps(parsed, ensure_ascii=False)
    assert not BOT_POSSESSIVE.search(dumped), where
    for leak in ("01's", "02's", "03's", "04's", "05's", "02''s"):
        assert leak not in raw, (where, leak)
        assert leak not in dumped, (where, leak)


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
async def test_served_openapi_has_no_bot_possessives(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, network: str
) -> None:
    settings = _settings(network)
    monkeypatch.setattr(openapi_spec, "get_settings", lambda: settings)
    json_response = await client.get("/v1/openapi.json")
    yaml_response = await client.get("/v1/openapi.yaml")
    assert json_response.status_code == 200
    assert yaml_response.status_code == 200
    _assert_no_bot_possessive(json_response.text, json.loads(json_response.text), f"{network} json")
    _assert_no_bot_possessive(yaml_response.text, yaml.safe_load(yaml_response.text), f"{network} yaml")
    rendered_json, rendered_yaml = openapi_spec.rendered_spec(settings)
    _assert_no_bot_possessive(rendered_json.decode("utf-8"), json.loads(rendered_json), f"{network} rendered json")
    _assert_no_bot_possessive(rendered_yaml.decode("utf-8"), yaml.safe_load(rendered_yaml), f"{network} rendered yaml")


def test_fastapi_openapi_has_no_bot_possessives() -> None:
    from app.main import create_app

    schema = create_app().openapi()
    dumped = json.dumps(schema, ensure_ascii=False)
    _assert_no_bot_possessive(dumped, schema, "app.openapi")


# ---------------------------------------------------------------- 3. OpenAPI completeness

DOCUMENTED = {
    "/v1/directory/{slug}/playground-trial": {"post"},
    "/v1/merchants": {"get"},
    "/api/l1-webhooks/subscriptions": {"get", "post"},
    "/api/l1-webhooks/subscriptions/prepaid-challenge": {"post"},
    "/api/l1-webhooks/subscriptions/{sub_id}": {"patch", "delete"},
    "/api/l1-webhooks/subscriptions/{sub_id}/deliveries": {"get"},
    "/api/l1-webhooks/subscriptions/{sub_id}/test": {"post"},
    "/api/agent-budgets/keys": {"get", "post"},
    "/api/agent-budgets/keys/{key_id}/revoke": {"post"},
}


def _settings(network: str) -> Settings:
    return get_settings().model_copy(update={"kaspa_network": network})


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
def test_openapi_documents_new_routes_on_both_networks(network: str) -> None:
    doc = yaml.safe_load(openapi_spec.rendered_spec(_settings(network))[1])
    for path, methods in DOCUMENTED.items():
        assert path in doc["paths"], path
        assert methods <= set(doc["paths"][path]), path
    for path in DOCUMENTED:
        if path.startswith("/api/"):
            for method in DOCUMENTED[path]:
                assert {"MerchantBearer": []} in doc["paths"][path][method]["security"], (path, method)
    assert "dagvault" not in str(doc).lower()


async def test_playground_trial_is_in_fastapi_schema(client: httpx.AsyncClient) -> None:
    from app.main import create_app

    live = create_app().openapi()["paths"]
    assert "post" in live["/v1/directory/{slug}/playground-trial"]


# ---------------------------------------------------------------- 4. merchants empty filters


@pytest.mark.parametrize(
    "query",
    [
        "category=&channel_type=&q=&limit=50&offset=0",
        "category=%20&channel_type=%20&q=%20",
        "category=%20%20&channel_type=%09",
    ],
)
async def test_public_merchants_treat_blank_filters_as_none(client: httpx.AsyncClient, query: str) -> None:
    response = await client.get(f"/v1/merchants?{query}")
    assert response.status_code == 200, response.text
    assert "merchants" in response.json()


async def test_public_merchants_still_reject_unknown_category(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/merchants?category=not-a-category")
    assert response.status_code == 422


# ---------------------------------------------------------------- 5. dynamic llms.txt


async def test_llms_txt_lists_live_public_endpoints_and_new_sections(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="weather")
    await seed_endpoint(sessionmaker, slug="hidden-one", address=OTHER_ADDRESS)
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "hidden-one").values(is_public_listed=False))
        await session.commit()
    response = await client.get("/llms.txt")
    assert response.status_code == 200
    body = response.text
    assert "## Live public directory listings" in body
    assert "- weather" in body
    assert "hidden-one" not in body
    for needle in (
        "/api/l1-webhooks/subscriptions",
        "X-KasGate-Agent-Key",
        "/api/agent-budgets/keys",
        "GET http://gateway.test/v1/merchants",
        "/v1/directory/{slug}/playground-trial",
    ):
        assert needle in body, needle


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
async def test_llms_txt_never_says_mainnet_is_not_launched(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, network: str
) -> None:
    settings = _settings(network)
    monkeypatch.setattr(api_routes, "get_settings", lambda: settings)
    response = await client.get("/llms.txt")
    assert response.status_code == 200
    body = response.text
    assert "Mainnet is not launched" not in body
    assert "https://gw.kasgate.app" in body
    assert "https://gw-testnet.kasgate.app" in body
    assert "dagvault" not in body.lower()
    assert "\u2014" not in body and "\u2013" not in body


def test_llms_txt_falls_back_without_listings() -> None:
    assert "No listing snapshot is available" in api_routes.render_llms_txt(None)
    assert "No endpoints are publicly listed" in api_routes.render_llms_txt([])


# ---------------------------------------------------------------- 6. pay_to_mode


async def _enable_private(maker: async_sessionmaker[AsyncSession], slug: str) -> None:
    async with maker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.slug == slug)
            .values(private_402_enabled=True, private_pubkey="ab" * 32, private_hd_xpub="kpub-test")
        )
        await session.commit()


def _listing(path: str, body: dict[str, Any], slug: str) -> dict[str, Any]:
    entries = body["endpoints"] if path == "/v1/directory" else body["items"]
    return next(entry for entry in entries if entry["slug"] == slug)


@pytest.mark.parametrize("path", ["/v1/directory", "/v1/catalog", "/.well-known/x402"])
async def test_pay_to_mode_on_every_discovery_surface(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], redis: Any, path: str
) -> None:
    await seed_endpoint(sessionmaker, slug="weather")
    await seed_endpoint(sessionmaker, slug="private-demo", address=OTHER_ADDRESS)
    before = await client.get(path)
    assert before.status_code == 200
    assert _listing(path, before.json(), "weather")["pay_to_mode"] == "static"
    assert _listing(path, before.json(), "private-demo")["pay_to_mode"] == "static"

    await _enable_private(sessionmaker, "private-demo")
    # Directory and catalog snapshots are cached for 30 s; drop them so the change is visible.
    await redis.delete("kasgate:catalog:v4", "kasgate:directory:v4")
    after = await client.get(path)
    assert after.status_code == 200
    private = _listing(path, after.json(), "private-demo")
    assert private["pay_to_mode"] == "per_request_402"
    assert "private402" in private
    assert _listing(path, after.json(), "weather")["pay_to_mode"] == "static"


def test_openapi_documents_pay_to_mode() -> None:
    doc = yaml.safe_load(CANONICAL.read_text(encoding="utf-8"))
    for schema in ("CatalogEndpoint", "DirectoryEntry"):
        prop = doc["components"]["schemas"][schema]["properties"]["pay_to_mode"]
        assert prop["enum"] == ["static", "per_request_402"], schema


# ---------------------------------------------------------------- 7. robots.txt


async def test_robots_txt(client: httpx.AsyncClient) -> None:
    response = await client.get("/robots.txt")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == "User-agent: *\nAllow: /\n"


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
def test_llms_txt_lists_only_real_mcp_tools(monkeypatch: pytest.MonkeyPatch, network: str) -> None:
    monkeypatch.setattr(api_routes, "get_settings", lambda: _settings(network))
    body = api_routes.render_llms_txt([])
    assert "call_free_trial" not in body
    assert "trial_status" not in body
    for tool in (
        "list_directory",
        "quote_endpoint",
        "call_paid_endpoint",
        "wallet_status",
        "agent_ledger_summary",
        "vault_open",
        "vault_check",
        "vault_close",
    ):
        assert tool in body, tool
    assert "@kasgate/mcp-server" in body
    assert "\u2014" not in body and "\u2013" not in body


async def test_llms_txt_route_has_no_nonexistent_mcp_tools(client: httpx.AsyncClient) -> None:
    response = await client.get("/llms.txt")
    assert response.status_code == 200
    assert "call_free_trial" not in response.text
    assert "trial_status" not in response.text
    assert "wallet_status" in response.text


_ = openapi_discovery
