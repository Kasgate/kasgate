"""gatekeeper_* MCP tools: real MCP protocol in-process, mocked GateKeeper over httpx.MockTransport, no network."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from mcp import Client
from test_mcp_server import structured

from kasgate_mcp import Config, build_server
from kasgate_mcp.gatekeeper_tools import (
    GATEKEEPER_PATHS,
    GATEKEEPER_TOOLS,
    validate_gatekeeper_base_url,
    validate_testnet_address,
    validate_tx_id,
)

KAS = 100_000_000
BASE = "http://gatekeeper.test"
SCHNORR = "kaspatest:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc655cyvcmd3"
ECDSA = "kaspatest:qyp57d2mmjmuczhh9rhnen4ev9weq6ztkkev5hu9n2c0pdcyqav8r2suna3hd6n"
SCRIPT_HASH = "kaspatest:ppakk4efunamcdw5uqglluwam94r747ftxdcyw423rx8rdyx9w4r78eljka3q"
MAINNET = "kaspa:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc6547zhh9u4"
TX_ID = "0123456789abcdef" * 4
ROUTE_RESULT = {
    "provider_url": "https://relay.test",
    "payment_mode": "channel_voucher",
    "amount_sompi": 1_000,
    "latency_ms": 12.5,
    "response_sha256": "ab" * 32,
    "data": {"ok": True},
}

Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def default_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == GATEKEEPER_PATHS["network_status"]:
        return httpx.Response(
            200,
            json={
                "network": "kaspa:testnet-10",
                "virtual_daa_score": 123,
                "is_synced": True,
            },
        )
    if path == GATEKEEPER_PATHS["fee_estimate"]:
        return httpx.Response(
            200,
            json={
                "network": "kaspa:testnet-10",
                "priority": 2.0,
                "normal": 1.0,
                "low": 1.0,
            },
        )
    if path.startswith("/v1/gatekeeper/addresses/"):
        return httpx.Response(
            200, json={"address": path.split("/")[4], "balance_sompi": 5 * KAS}
        )
    if path.startswith("/v1/gatekeeper/transactions/"):
        return httpx.Response(200, json={"tx_id": path.split("/")[4], "accepted": True})
    if path == GATEKEEPER_PATHS["health"]:
        return httpx.Response(200, json={"status": "ok"})
    if path == GATEKEEPER_PATHS["route"]:
        return httpx.Response(200, json=ROUTE_RESULT)
    return httpx.Response(404, json={"error": "not_found"})


def make(
    handler: Handler = default_handler,
    *,
    base: str | None = BASE,
    max_price_sompi: int = 20 * KAS,
) -> tuple[Any, Recorder]:
    recorder = Recorder(handler)
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    cfg = Config(
        gateway_url="http://gateway.test",
        gatekeeper_url=base,
        max_price_sompi=max_price_sompi,
    )
    return build_server(cfg, http_client=http), recorder


async def call(server: Any, tool: str, args: dict[str, Any] | None = None) -> Any:
    async with Client(server) as client:
        return await client.call_tool(tool, args or {})


def error_text(result: Any) -> str:
    assert result.is_error
    return str(result.content[0].text)


async def test_all_six_tools_are_registered() -> None:
    server, _ = make()
    async with Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) >= GATEKEEPER_TOOLS
    assert len(GATEKEEPER_TOOLS) == 6
    assert tools["gatekeeper_address_summary"].input_schema["required"] == ["address"]
    assert tools["gatekeeper_tx_summary"].input_schema["required"] == ["tx_id"]
    assert set(tools["gatekeeper_route"].input_schema["properties"]) == {
        "method",
        "path",
        "body",
        "max_spend_sompi",
        "purpose",
    }
    for name in (
        "gatekeeper_network_status",
        "gatekeeper_fee_estimate",
        "gatekeeper_health",
    ):
        assert tools[name].input_schema.get("required") in (None, [])


async def test_network_status() -> None:
    server, recorder = make()
    result = structured(await call(server, "gatekeeper_network_status"))
    assert result["virtual_daa_score"] == 123
    assert [str(r.url) for r in recorder.requests] == [
        f"{BASE}/v1/gatekeeper/network/status"
    ]
    assert recorder.requests[0].method == "GET"


async def test_fee_estimate() -> None:
    server, recorder = make()
    assert structured(await call(server, "gatekeeper_fee_estimate"))["priority"] == 2.0
    assert str(recorder.requests[0].url) == f"{BASE}/v1/gatekeeper/fees/estimate"


async def test_health() -> None:
    server, recorder = make()
    assert structured(await call(server, "gatekeeper_health")) == {"status": "ok"}
    assert str(recorder.requests[0].url) == f"{BASE}/v1/gatekeeper/health"


@pytest.mark.parametrize("address", [SCHNORR, ECDSA, SCRIPT_HASH])
async def test_address_summary(address: str) -> None:
    server, recorder = make()
    result = structured(
        await call(server, "gatekeeper_address_summary", {"address": address})
    )
    assert result["address"] == address
    assert (
        str(recorder.requests[0].url)
        == f"{BASE}/v1/gatekeeper/addresses/{address}/summary"
    )


@pytest.mark.parametrize(
    ("address", "message"),
    [
        (MAINNET, "mainnet"),
        ("KASPA:" + MAINNET[6:], "mainnet"),
        (SCHNORR.upper(), "lowercase kaspatest"),
        (SCHNORR[:-1] + ("q" if SCHNORR[-1] != "q" else "p"), "checksum"),
        (SCHNORR[:-2], "lowercase kaspatest"),
        ("kaspatest:" + "q" * 61, "checksum"),
        ("kaspasim:" + SCHNORR[10:], "lowercase kaspatest"),
        (SCHNORR + "/../x", "lowercase kaspatest"),
        (" " + SCHNORR, "lowercase kaspatest"),
        (SCHNORR.replace("q", "b", 1), "lowercase kaspatest"),
        ("", "lowercase kaspatest"),
    ],
)
async def test_bad_addresses_never_reach_gatekeeper(address: str, message: str) -> None:
    server, recorder = make()
    assert message in error_text(
        await call(server, "gatekeeper_address_summary", {"address": address})
    )
    assert recorder.requests == []


async def test_tx_summary() -> None:
    server, recorder = make()
    result = structured(await call(server, "gatekeeper_tx_summary", {"tx_id": TX_ID}))
    assert result == {"tx_id": TX_ID, "accepted": True}
    assert (
        str(recorder.requests[0].url)
        == f"{BASE}/v1/gatekeeper/transactions/{TX_ID}/summary"
    )


@pytest.mark.parametrize(
    "tx_id",
    [
        TX_ID.upper(),
        TX_ID[:-1],
        TX_ID + "0",
        "g" * 64,
        "",
        "../" + TX_ID[3:],
        TX_ID[:63] + " ",
        "0x" + TX_ID[2:],
    ],
)
async def test_bad_tx_ids_never_reach_gatekeeper(tx_id: str) -> None:
    server, recorder = make()
    assert "64 lowercase hex" in error_text(
        await call(server, "gatekeeper_tx_summary", {"tx_id": tx_id})
    )
    assert recorder.requests == []


def test_validators_directly() -> None:
    assert validate_testnet_address(SCHNORR) == SCHNORR
    assert validate_tx_id(TX_ID) == TX_ID
    for bad in (None, 1, b"x"):
        with pytest.raises(Exception, match="must be a string"):
            validate_testnet_address(bad)
        with pytest.raises(Exception, match="64 lowercase hex"):
            validate_tx_id(bad)


async def test_route_posts_the_request_and_returns_the_route_result() -> None:
    server, recorder = make()
    args = {
        "method": "post",
        "path": "/v1//quote/?x=1",
        "body": {"q": 1},
        "max_spend_sompi": 5_000,
    }
    result = structured(await call(server, "gatekeeper_route", args))
    assert result == ROUTE_RESULT
    request = recorder.requests[0]
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/v1/gatekeeper/route")
    assert json.loads(request.content) == {
        "method": "POST",
        "path": "v1/quote?x=1",
        "body": json.dumps({"q": 1}),
        "max_spend_sompi": 5_000,
        "purpose": "gatekeeper_route",
    }


async def test_route_forwards_the_default_purpose() -> None:
    server, recorder = make()
    await call(server, "gatekeeper_route", {})
    assert json.loads(recorder.requests[0].content)["purpose"] == "gatekeeper_route"


async def test_route_forwards_a_custom_purpose() -> None:
    server, recorder = make()
    await call(server, "gatekeeper_route", {"purpose": "fee-estimate"})
    await call(server, "gatekeeper_route", {"purpose": "x" * 200})
    assert [json.loads(r.content)["purpose"] for r in recorder.requests] == [
        "fee-estimate",
        "x" * 200,
    ]


@pytest.mark.parametrize("purpose", ["", "   ", "x" * 201, 5, True])
async def test_route_invalid_purpose_never_reaches_gatekeeper(purpose: Any) -> None:
    server, recorder = make()
    result = await call(server, "gatekeeper_route", {"purpose": purpose})
    assert result.is_error
    assert recorder.requests == []


async def test_route_cap_defaults_to_and_never_exceeds_the_server_ceiling() -> None:
    server, recorder = make(max_price_sompi=2 * KAS)
    await call(server, "gatekeeper_route", {})
    await call(server, "gatekeeper_route", {"max_spend_sompi": 10**15})
    sent = [
        json.loads(request.content)["max_spend_sompi"] for request in recorder.requests
    ]
    assert sent == [2 * KAS, 2 * KAS]
    assert json.loads(recorder.requests[0].content)["body"] is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"method": "TRACE"}, "method must be one of"),
        ({"path": "https://evil.test/"}, "relative URL path"),
        ({"path": "//evil.test"}, "relative URL path"),
        ({"path": "a/%2e%2e/b"}, "traversal"),
        ({"method": "GET", "body": "x"}, "GET request cannot carry a body"),
        ({"max_spend_sompi": 0}, "positive integer"),
        ({"max_spend_sompi": -5}, "positive integer"),
    ],
)
async def test_route_input_is_validated_before_calling_out(
    args: dict[str, Any], message: str
) -> None:
    server, recorder = make()
    assert message in error_text(await call(server, "gatekeeper_route", args))
    assert recorder.requests == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_sompi": 20 * KAS + 1},
        {"amount_sompi": True},
        {"amount_sompi": "1000"},
        {"amount_sompi": -1},
        {"payment_mode": "card"},
        {"response_sha256": "AB" * 32},
        {"response_sha256": "ab" * 31},
        {"latency_ms": -1},
        {"latency_ms": "fast"},
        {"provider_url": "file:///etc/passwd"},
        {"extra": 1},
    ],
)
async def test_malformed_route_results_are_refused(overrides: dict[str, Any]) -> None:
    payload = {**ROUTE_RESULT, **overrides}
    server, _ = make(lambda request: httpx.Response(200, json=payload))
    error_text(await call(server, "gatekeeper_route", {}))


async def test_route_result_missing_a_field_is_refused() -> None:
    payload = {key: value for key, value in ROUTE_RESULT.items() if key != "data"}
    server, _ = make(lambda request: httpx.Response(200, json=payload))
    assert "malformed" in error_text(await call(server, "gatekeeper_route", {}))


async def test_route_above_the_requested_cap_is_reported() -> None:
    server, _ = make()
    assert "above the requested cap" in error_text(
        await call(server, "gatekeeper_route", {"max_spend_sompi": 999})
    )


async def test_unset_base_url_disables_the_tools() -> None:
    server, recorder = make(base=None)
    for tool, args in (
        ("gatekeeper_health", {}),
        ("gatekeeper_tx_summary", {"tx_id": TX_ID}),
    ):
        assert "GATEKEEPER_BASE_URL is not set" in error_text(
            await call(server, tool, args)
        )
    assert recorder.requests == []


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(402, json={"x402Version": 2}), "402 payment required"),
        (httpx.Response(503, text="node down"), "GateKeeper answered 503: node down"),
        (httpx.Response(404, json={"error": "not_found"}), "GateKeeper answered 404"),
        (httpx.Response(200, text="<html>"), "non-JSON"),
        (httpx.Response(200, json=[1, 2]), "unexpected JSON shape"),
        (
            httpx.Response(200, json={"network": "kaspa:mainnet"}),
            "only kaspa:testnet-10",
        ),
        (
            httpx.Response(302, headers={"location": "http://169.254.169.254/"}),
            "GateKeeper answered 302",
        ),
    ],
)
async def test_gatekeeper_errors_are_tool_errors(
    response: httpx.Response, message: str
) -> None:
    server, recorder = make(lambda request: response)
    assert message in error_text(await call(server, "gatekeeper_network_status"))
    assert len(recorder.requests) == 1


async def test_transport_errors_are_tool_errors() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    server, _ = make(boom)
    assert "GateKeeper request failed: ConnectError" in error_text(
        await call(server, "gatekeeper_fee_estimate")
    )


def test_base_url_from_env() -> None:
    assert Config.from_env({}).gatekeeper_url is None
    assert Config.from_env({"GATEKEEPER_BASE_URL": "  "}).gatekeeper_url is None
    cfg = Config.from_env({"GATEKEEPER_BASE_URL": "https://gk.example/p/gatekeeper/"})
    assert cfg.gatekeeper_url == "https://gk.example/p/gatekeeper"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://gk.example",
        "gk.example",
        "https://",
        "https://user:pw@gk.example",
        "https://gk.example?x=1",
        "https://gk.example#x",
        "https://gk.example:99999",
        "https://gk .example",
    ],
)
def test_bad_base_urls_stop_the_server(url: str) -> None:
    with pytest.raises(ValueError):
        validate_gatekeeper_base_url(url)
    with pytest.raises(SystemExit):
        Config.from_env({"GATEKEEPER_BASE_URL": url})
