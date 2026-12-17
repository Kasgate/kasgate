"""Baseline security headers on gateway responses (app.security_headers.SecurityHeadersMiddleware)."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from app.security_headers import HSTS_VALUE, SecurityHeadersMiddleware
from tests.conftest import Seed

BASELINE = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
}


def _assert_baseline(response: httpx.Response) -> None:
    for name, value in BASELINE.items():
        assert response.headers.get(name) == value, name


@pytest.mark.parametrize("path", ["/healthz", "/v1/pay/config"])
async def test_baseline_headers_on_gateway_responses(client: httpx.AsyncClient, seeded: Seed, path: str) -> None:
    response = await client.get(path)
    _assert_baseline(response)
    # Plain-HTTP local request on testnet-10: no HSTS (browsers ignore it over HTTP anyway).
    assert "strict-transport-security" not in response.headers


@pytest.mark.parametrize("path", ["/healthz", "/v1/pay/config"])
async def test_hsts_behind_a_tls_terminating_proxy(client: httpx.AsyncClient, seeded: Seed, path: str) -> None:
    response = await client.get(path, headers={"X-Forwarded-Proto": "https"})
    _assert_baseline(response)
    assert response.headers["strict-transport-security"] == HSTS_VALUE == "max-age=31536000; includeSubDomains"


async def test_headers_on_errors_and_cors_preflight(client: httpx.AsyncClient, seeded: Seed) -> None:
    missing = await client.get("/v1/does-not-exist")
    assert missing.status_code == 404
    _assert_baseline(missing)
    preflight = await client.options(
        "/v1/pay/config",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"},
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:3000"  # CORS untouched
    _assert_baseline(preflight)


def _mini_app(**kwargs: Any) -> FastAPI:
    mini = FastAPI()

    @mini.get("/own")
    async def own() -> JSONResponse:
        return JSONResponse({"ok": True}, headers={"X-Frame-Options": "SAMEORIGIN"})

    @mini.get("/plain")
    async def plain() -> dict[str, bool]:
        return {"ok": True}

    mini.add_middleware(SecurityHeadersMiddleware, **kwargs)
    return mini


def test_existing_headers_are_never_overwritten() -> None:
    with TestClient(_mini_app()) as test_client:
        response = test_client.get("/own")
    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_hsts_is_always_sent_on_mainnet() -> None:
    with TestClient(_mini_app(kaspa_network="kaspa:mainnet")) as test_client:
        response = test_client.get("/plain")
    assert response.headers["strict-transport-security"] == HSTS_VALUE
    with TestClient(_mini_app(kaspa_network="kaspa:testnet-10")) as test_client:
        assert "strict-transport-security" not in test_client.get("/plain").headers
        assert (
            test_client.get("/plain", headers={"X-Forwarded-Proto": "https"}).headers["strict-transport-security"]
            == HSTS_VALUE
        )
