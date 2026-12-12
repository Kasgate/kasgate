"""Wave 4C PR-4C-0: unit tests for infra/deploy/preflight-mainnet-rpc.py (read-only Option 1 mainnet pre-flight).

Everything is mocked or served from a loopback HTTP server: no test touches the public internet, a VPS, a database or
Redis. The script has a hyphen in its name, so it is loaded by path.
"""

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "deploy" / "preflight-mainnet-rpc.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("preflight_mainnet_rpc", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their annotations through sys.modules
    spec.loader.exec_module(module)
    return module


pf = _load()

GENESIS = "00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc"
GOOD_INFO: dict[str, Any] = {
    "networkId": "mainnet",
    "isSynced": True,
    "hasUtxoIndex": True,
    "virtualDaaScore": 616348366,
    "serverVersion": "2.1.0",
}
KASPA_REST = "https://api.kaspa.org"
BASE_RPC = "https://mainnet.base.org"
TRON = "https://api.trongrid.io"
SECRETS = ["SUPER_SECRET_KEY", "hunter2pass", "SECRETQUERYVAL", "TRONKEY-abcdef123456"]


# ------------------------------------------------------------------------------------------------ fakes


class FakeHttp:
    """Routes `METHOD url-without-query` to a handler returning (status, body); records every request."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.routes: dict[str, Callable[[Any], Any]] = {
            f"GET {KASPA_REST}/info/network": lambda _r: (200, {"networkName": "kaspa-mainnet"}),
            f"GET {KASPA_REST}/info/virtual-chain-blue-score": lambda _r: (200, {"blueScore": 614233508}),
            f"GET {KASPA_REST}/info/kaspad": lambda _r: (200, {"isSynced": True, "isUtxoIndexed": True}),
            f"POST {BASE_RPC}": lambda r: (200, {"jsonrpc": "2.0", "id": json.loads(r.body)["id"], "result": "0x2105"}),
            f"POST {TRON}/walletsolidity/getblockbynum": lambda _r: (200, {"blockID": GENESIS}),
        }

    def set(self, route: str, handler: Callable[[Any], Any]) -> "FakeHttp":
        self.routes[route] = handler
        return self

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        handler = self.routes.get(f"{request.method} {request.url}")
        if handler is None:
            raise pf.PreflightError("unreachable", "endpoint is unreachable")
        outcome = handler(request)
        if isinstance(outcome, BaseException):
            raise outcome
        status, body = outcome
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return pf.HttpResult(status=status, body=raw)


async def good_kaspa(url: str | None, timeout_s: float) -> tuple[Mapping[str, Any], str | None]:
    return dict(GOOD_INFO), url or "wss://kate.kaspa.red/kaspa/mainnet/wrpc/borsh"


def kaspa_returning(info: Mapping[str, Any]) -> Callable[[str | None, float], Any]:
    async def fetch(url: str | None, timeout_s: float) -> tuple[Mapping[str, Any], str | None]:
        return info, url

    return fetch


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def cli(
    argv: list[str],
    *,
    http: Any | None = None,
    kaspa: Any = good_kaspa,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    code = pf.main(argv, environ=environ or {}, http=http or FakeHttp(), kaspa_info=kaspa, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


# ------------------------------------------------------------------------------------------------ happy path


def test_happy_path_human_output_and_exit_zero() -> None:
    code, out, err = cli([])
    assert code == 0 and err == ""
    assert out.count("[PASS]") == 4 and "[FAIL]" not in out
    assert "RESULT: OK (4/4 checks passed)" in out
    assert "virtual_daa_score=616348366" in out and "blue_score=614233508" in out
    assert "chain_id=8453" in out and f"genesis_block_id={GENESIS}" in out
    assert out.count("latency=") == 4


def test_happy_path_json_output() -> None:
    code, out, _ = cli(["--json"])
    assert code == 0
    doc = json.loads(out)
    assert doc["ok"] is True
    checks = {c["name"]: c for c in doc["checks"]}
    assert set(checks) == {"kaspa_wrpc", "kaspa_rest", "base_evm_rpc", "tron_solidity_rest"}
    assert all(c["ok"] and c["error"] is None and isinstance(c["latency_ms"], int | float) for c in checks.values())
    assert checks["kaspa_wrpc"]["detail"]["virtual_daa_score"] == 616348366
    assert checks["kaspa_wrpc"]["detail"]["network"] == "mainnet"
    assert checks["kaspa_rest"]["detail"]["blue_score"] == 614233508
    assert checks["base_evm_rpc"]["detail"]["chain_id"] == 8453
    assert checks["tron_solidity_rest"]["detail"]["genesis_ok"] is True
    assert checks["kaspa_wrpc"]["endpoint"].startswith("public-resolver")


@pytest.mark.parametrize("reported", ["mainnet", "kaspa:mainnet", " KASPA:MAINNET ", "Mainnet"])
def test_kaspa_network_normalisation_accepts_mainnet_spellings(reported: str) -> None:
    result = run(
        pf.check_kaspa_wrpc("wss://node.example.com", 2, kaspa_returning({**GOOD_INFO, "networkId": reported}))
    )
    assert result.ok, result.error


# ------------------------------------------------------------------------------------------------ Kaspa wRPC


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"networkId": "testnet-10"}, "wrong_network"),
        ({"networkId": "kaspa:testnet-10"}, "wrong_network"),
        ({"networkId": "testnet-11"}, "wrong_network"),
        ({"networkId": "mainnet-fork"}, "wrong_network"),
        ({"networkId": None}, "wrong_network"),
        ({"networkId": 1}, "wrong_network"),
        ({"networkId": ""}, "wrong_network"),
        ({"isSynced": False}, "not_synced"),
        ({"isSynced": None}, "not_synced"),
        ({"isSynced": "true"}, "not_synced"),
        ({"isSynced": 1}, "not_synced"),
        ({"hasUtxoIndex": False}, "no_utxo_index"),
        ({"hasUtxoIndex": None}, "no_utxo_index"),
        ({"hasUtxoIndex": "true"}, "no_utxo_index"),
        ({"virtualDaaScore": None}, "malformed_reply"),
        ({"virtualDaaScore": True}, "malformed_reply"),
        ({"virtualDaaScore": -1}, "malformed_reply"),
        ({"virtualDaaScore": 2**63}, "malformed_reply"),
        ({"virtualDaaScore": "616348366"}, "malformed_reply"),
    ],
)
def test_kaspa_wrpc_fails_closed_on_bad_server_info(patch: dict[str, Any], code: str) -> None:
    result = run(pf.check_kaspa_wrpc("wss://node.example.com", 2, kaspa_returning({**GOOD_INFO, **patch})))
    assert not result.ok and result.error_code == code


def test_kaspa_wrpc_missing_keys_fail_closed() -> None:
    for key in ("networkId", "isSynced", "hasUtxoIndex", "virtualDaaScore"):
        info = {k: v for k, v in GOOD_INFO.items() if k != key}
        result = run(pf.check_kaspa_wrpc("wss://node.example.com", 2, kaspa_returning(info)))
        assert not result.ok, key


def test_kaspa_wrpc_non_mapping_reply_fails_closed() -> None:
    async def weird(url: str | None, timeout_s: float) -> Any:
        return ["not", "a", "mapping"], url

    result = run(pf.check_kaspa_wrpc("wss://node.example.com", 2, weird))
    assert not result.ok and result.error_code == "malformed_reply"


def test_kaspa_wrpc_transport_timeout_and_sdk_errors() -> None:
    async def boom(url: str | None, timeout_s: float) -> Any:
        raise ConnectionRefusedError("refused wss://node.example.com/v1/SUPER_SECRET_KEY")

    async def hang(url: str | None, timeout_s: float) -> Any:
        await asyncio.sleep(30)

    async def timed_out(url: str | None, timeout_s: float) -> Any:
        raise TimeoutError

    async def no_sdk(url: str | None, timeout_s: float) -> Any:
        raise ImportError("No module named kaspa")

    assert run(pf.check_kaspa_wrpc("wss://node.example.com", 2, boom)).error_code == "unreachable"
    assert run(pf.check_kaspa_wrpc("wss://node.example.com", 2, timed_out)).error_code == "timeout"
    assert run(pf.check_kaspa_wrpc("wss://node.example.com", 2, no_sdk)).error_code == "sdk_missing"
    started = time.monotonic()
    result = run(pf.check_kaspa_wrpc("wss://node.example.com", 0.2, hang))
    assert result.error_code == "timeout" and time.monotonic() - started < 5


@pytest.mark.parametrize(
    "url",
    [
        "http://node.example.com",  # wrong scheme
        "ws://node.example.com:17110",  # cleartext ws only for loopback
        "wss://user:hunter2pass@node.example.com",  # userinfo
        "wss://node.example.com/#frag",
        "wss://169.254.169.254",
        "wss://2852039166",
        "wss://",
        "wss://node.example.com/ path",
    ],
)
def test_kaspa_wrpc_rejects_bad_urls_without_connecting(url: str) -> None:
    calls: list[str | None] = []

    async def spy(u: str | None, timeout_s: float) -> Any:
        calls.append(u)
        return dict(GOOD_INFO), u

    result = run(pf.check_kaspa_wrpc(url, 2, spy))
    assert not result.ok and result.error_code == "invalid_url" and calls == []
    assert "hunter2pass" not in json.dumps(result.as_json())


def test_kaspa_wrpc_allows_loopback_plain_ws() -> None:
    assert run(pf.check_kaspa_wrpc("ws://127.0.0.1:17110", 2, good_kaspa)).ok


def test_default_fetch_uses_borsh_mainnet_and_retries_the_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []

    class FakeNetworkId:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeResolver:
        pass

    class FakeRpcClient:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)
            self.kwargs = kwargs
            self.url = "wss://eva.kaspa.green/kaspa/mainnet/wrpc/borsh"

        async def connect(self, **_kwargs: Any) -> None:
            if len(created) < 3:  # the first two Resolver picks never answer
                raise RuntimeError("dead node wss://x.example.com/v1/SUPER_SECRET_KEY")

        async def get_server_info(self) -> dict[str, Any]:
            return dict(GOOD_INFO)

        async def disconnect(self) -> None:
            return None

    fake = ModuleType("kaspa")
    fake.NetworkId = FakeNetworkId  # type: ignore[attr-defined]
    fake.Resolver = FakeResolver  # type: ignore[attr-defined]
    fake.RpcClient = FakeRpcClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kaspa", fake)

    result = run(pf.check_kaspa_wrpc(None, 2))
    assert result.ok, result.error
    assert len(created) == 3 and all(c["encoding"] == "borsh" and "resolver" in c for c in created)
    assert created[0]["network_id"].name == "mainnet"
    assert result.endpoint == "public-resolver -> wss://eva.kaspa.green"

    created.clear()  # a pinned URL gets ONE attempt and the SDK's message (which embeds the URL) never leaks
    pinned = run(pf.check_kaspa_wrpc("wss://x.example.com/v1/SUPER_SECRET_KEY", 2))
    assert not pinned.ok and pinned.error_code == "unreachable" and len(created) == 1
    assert created[0]["url"].endswith("SUPER_SECRET_KEY")
    assert "SUPER_SECRET_KEY" not in json.dumps(pinned.as_json())


# ------------------------------------------------------------------------------------------------ Kaspa REST


def test_kaspa_rest_happy_path() -> None:
    result = run(pf.check_kaspa_rest(KASPA_REST, 2, FakeHttp()))
    assert result.ok and result.detail == {"network_name": "kaspa-mainnet", "blue_score": 614233508, "is_synced": True}
    assert result.endpoint == KASPA_REST


@pytest.mark.parametrize("path", ["/info/network", "/info/virtual-chain-blue-score", "/info/kaspad"])
@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ((503, {"error": "down"}), "http_status"),
        ((301, b""), "http_status"),
        ((404, {}), "http_status"),
        ((200, b"<html>not json</html>"), "malformed_reply"),
        ((200, b"\xff\xfe"), "malformed_reply"),
        (pf.PreflightError("timeout", "request timed out"), "timeout"),
        (pf.PreflightError("response_too_large", "reply body exceeds the size cap"), "response_too_large"),
        (pf.PreflightError("unreachable", "endpoint is unreachable"), "unreachable"),
        (OSError("boom https://api.kaspa.org/v2/SUPER_SECRET_KEY"), "unexpected_error"),
    ],
)
def test_kaspa_rest_fails_closed_on_each_endpoint(path: str, outcome: Any, code: str) -> None:
    http = FakeHttp().set(f"GET {KASPA_REST}{path}", lambda _r: outcome)
    result = run(pf.check_kaspa_rest(KASPA_REST, 2, http))
    assert not result.ok and result.error_code == code
    assert "SUPER_SECRET_KEY" not in json.dumps(result.as_json())


@pytest.mark.parametrize(
    ("path", "body", "code"),
    [
        ("/info/network", {"networkName": "kaspa-testnet-10"}, "wrong_network"),
        ("/info/network", {}, "wrong_network"),
        ("/info/network", [], "wrong_network"),
        ("/info/virtual-chain-blue-score", {}, "malformed_reply"),
        ("/info/virtual-chain-blue-score", {"blueScore": "614233508"}, "malformed_reply"),
        ("/info/virtual-chain-blue-score", {"blueScore": True}, "malformed_reply"),
        ("/info/virtual-chain-blue-score", {"blueScore": -5}, "malformed_reply"),
        ("/info/virtual-chain-blue-score", [1], "malformed_reply"),
        ("/info/kaspad", {}, "malformed_reply"),
        ("/info/kaspad", {"isSynced": "true"}, "malformed_reply"),
        ("/info/kaspad", {"isSynced": False}, "not_synced"),
    ],
)
def test_kaspa_rest_fails_closed_on_bad_fields(path: str, body: Any, code: str) -> None:
    http = FakeHttp().set(f"GET {KASPA_REST}{path}", lambda _r: (200, body))
    result = run(pf.check_kaspa_rest(KASPA_REST, 2, http))
    assert not result.ok and result.error_code == code


def test_kaspa_rest_oversized_body_is_rejected_before_parsing() -> None:
    huge = b'{"blueScore": 1, "pad": "' + b"a" * (pf.MAX_RESPONSE_BYTES + 10) + b'"}'
    http = FakeHttp().set(f"GET {KASPA_REST}/info/virtual-chain-blue-score", lambda _r: (200, huge))
    result = run(pf.check_kaspa_rest(KASPA_REST, 2, http))
    assert not result.ok and result.error_code == "response_too_large"


@pytest.mark.parametrize(
    "url",
    [
        "http://api.kaspa.org",
        "https://api.kaspa.org?api_key=SECRETQUERYVAL",
        "https://user:hunter2pass@api.kaspa.org",
        "ftp://api.kaspa.org",
        "api.kaspa.org",
    ],
)
def test_kaspa_rest_rejects_bad_urls(url: str) -> None:
    http = FakeHttp()
    result = run(pf.check_kaspa_rest(url, 2, http))
    assert not result.ok and result.error_code == "invalid_url" and http.requests == []
    assert not any(s in json.dumps(result.as_json()) for s in SECRETS)


def test_kaspa_rest_only_issues_get_requests_and_never_sends_credentials() -> None:
    http = FakeHttp()
    run(pf.check_kaspa_rest(KASPA_REST, 2, http))
    assert {r.method for r in http.requests} == {"GET"} and len(http.requests) == 3
    assert all("TRON-PRO-API-KEY" not in r.headers and r.body is None for r in http.requests)


# ------------------------------------------------------------------------------------------------ Base EVM


def test_base_happy_path_sends_eth_chain_id() -> None:
    http = FakeHttp()
    result = run(pf.check_base_evm(BASE_RPC, 2, http))
    assert result.ok and result.detail == {"chain_id": 8453, "chain_id_hex": "0x2105"}
    sent = json.loads(http.requests[0].body)
    assert sent == {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
    assert http.requests[0].method == "POST"


@pytest.mark.parametrize(
    ("result_value", "code"),
    [
        ("0x1", "chain_id_mismatch"),  # Ethereum mainnet
        ("0x14a34", "chain_id_mismatch"),  # Base Sepolia
        ("0xaa36a7", "chain_id_mismatch"),
        ("0x0", "chain_id_mismatch"),
        ("0x", "malformed_reply"),
        ("0x0x2105", "malformed_reply"),
        ("0x02105", "malformed_reply"),  # leading zero: not a canonical quantity
        ("8453", "malformed_reply"),
        ("0xzz", "malformed_reply"),
        ("0x" + "f" * 40, "malformed_reply"),
        (8453, "malformed_reply"),
        (None, "malformed_reply"),
        (["0x2105"], "malformed_reply"),
    ],
)
def test_base_wrong_or_malformed_chain_id_fails_closed(result_value: Any, code: str) -> None:
    http = FakeHttp().set(f"POST {BASE_RPC}", lambda _r: (200, {"jsonrpc": "2.0", "id": 1, "result": result_value}))
    result = run(pf.check_base_evm(BASE_RPC, 2, http))
    assert not result.ok and result.error_code == code


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "key SUPER_SECRET_KEY invalid"}},
            "rpc_error",
        ),
        ({"jsonrpc": "2.0", "id": 1, "result": "0x2105", "error": {"code": 1}}, "rpc_error"),
        ({"jsonrpc": "2.0", "id": 2, "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "2.0", "id": "1", "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "2.0", "id": True, "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "2.0", "id": 1.0, "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "2.0", "id": None, "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "2.0", "result": "0x2105"}, "id_mismatch"),
        ({"jsonrpc": "1.0", "id": 1, "result": "0x2105"}, "malformed_reply"),
        ({"id": 1, "result": "0x2105"}, "malformed_reply"),
        ([{"jsonrpc": "2.0", "id": 1, "result": "0x2105"}], "malformed_reply"),  # a batch is not a single reply
        ("0x2105", "malformed_reply"),
    ],
)
def test_base_malformed_json_rpc_envelope_fails_closed(body: Any, code: str) -> None:
    http = FakeHttp().set(f"POST {BASE_RPC}", lambda _r: (200, body))
    result = run(pf.check_base_evm(BASE_RPC, 2, http))
    assert not result.ok and result.error_code == code
    assert "SUPER_SECRET_KEY" not in json.dumps(result.as_json())  # the RPC's own error text is never echoed


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ((500, {}), "http_status"),
        ((302, b""), "http_status"),
        ((200, b"not json"), "malformed_reply"),
        (pf.PreflightError("timeout", "request timed out"), "timeout"),
        (pf.PreflightError("unreachable", "endpoint is unreachable"), "unreachable"),
        (TimeoutError(), "timeout"),
        (RuntimeError("x"), "unexpected_error"),
    ],
)
def test_base_transport_errors_fail_closed(outcome: Any, code: str) -> None:
    http = FakeHttp().set(f"POST {BASE_RPC}", lambda _r: outcome)
    result = run(pf.check_base_evm(BASE_RPC, 2, http))
    assert not result.ok and result.error_code == code


@pytest.mark.parametrize(
    "url", ["http://mainnet.base.org", "https://u:hunter2pass@mainnet.base.org", "wss://base.example.com"]
)
def test_base_rejects_bad_urls(url: str) -> None:
    http = FakeHttp()
    result = run(pf.check_base_evm(url, 2, http))
    assert not result.ok and result.error_code == "invalid_url" and http.requests == []


# ------------------------------------------------------------------------------------------------ Tron solidity


def test_tron_happy_path_posts_num_zero_to_the_solidity_node() -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(TRON, None, 2, http))
    assert result.ok and result.detail["genesis_ok"] is True and result.detail["genesis_block_id"] == GENESIS
    request = http.requests[0]
    assert request.url == f"{TRON}/walletsolidity/getblockbynum" and json.loads(request.body) == {"num": 0}
    assert "TRON-PRO-API-KEY" not in request.headers  # no key configured, none sent


def test_tron_api_key_is_sent_as_a_header_only() -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(TRON, "TRONKEY-abcdef123456", 2, http))
    assert result.ok
    assert http.requests[0].headers["TRON-PRO-API-KEY"] == "TRONKEY-abcdef123456"
    assert "TRONKEY-abcdef123456" not in http.requests[0].url
    assert "TRONKEY" not in json.dumps(result.as_json())


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"blockID": "0" * 64}, "wrong_genesis"),
        ({"blockID": "0000000000000000" + "a" * 48}, "wrong_genesis"),
        ({"blockID": "NILE-testnet"}, "wrong_genesis"),
        ({}, "malformed_reply"),
        ({"block_header": {}}, "malformed_reply"),
        ({"blockID": None}, "malformed_reply"),
        ({"blockID": 5}, "malformed_reply"),
        ([GENESIS], "malformed_reply"),
    ],
)
def test_tron_wrong_or_missing_genesis_fails_closed(body: Any, code: str) -> None:
    http = FakeHttp().set(f"POST {TRON}/walletsolidity/getblockbynum", lambda _r: (200, body))
    result = run(pf.check_tron_solidity(TRON, None, 2, http))
    assert not result.ok and result.error_code == code


def test_tron_genesis_comparison_is_case_insensitive_but_exact() -> None:
    http = FakeHttp().set(f"POST {TRON}/walletsolidity/getblockbynum", lambda _r: (200, {"blockID": GENESIS.upper()}))
    assert run(pf.check_tron_solidity(TRON, None, 2, http)).ok


@pytest.mark.parametrize(
    "path",
    [
        "/wallet/getblockbynum",
        "/walletsolidity",
        "/walletsolidity/../wallet/getnowblock",
        "walletsolidity/x",
        "/jsonrpc",
        "",
    ],
)
def test_tron_non_solidity_path_is_rejected_without_a_request(path: str) -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(TRON, None, 2, http, path=path))
    assert not result.ok and result.error_code == "not_solidity_path" and http.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://tron.example.com/wallet",
        "https://tron.example.com/walletsolidity/",
        "https://tron.example.com/a/wallet/b",
    ],
)
def test_tron_base_url_with_a_wallet_segment_is_rejected(url: str) -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(url, None, 2, http))
    assert not result.ok and result.error_code == "not_solidity_path" and http.requests == []


@pytest.mark.parametrize("key", ["bad key", "k\r\nX-Evil: 1", "x" * 300, "ключ"])
def test_tron_invalid_api_key_is_rejected_without_echoing_it(key: str) -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(TRON, key, 2, http))
    assert not result.ok and result.error_code == "invalid_api_key" and http.requests == []
    assert key not in json.dumps(result.as_json())


@pytest.mark.parametrize(
    "outcome",
    [
        (500, {}),
        (429, {"Error": "rate limited"}),
        (302, b""),
        (200, b"<html>"),
        pf.PreflightError("timeout", "request timed out"),
        pf.PreflightError("unreachable", "endpoint is unreachable"),
        pf.PreflightError("tls_error", "TLS handshake or certificate verification failed"),
        OSError("boom"),
    ],
)
def test_tron_transport_errors_fail_closed(outcome: Any) -> None:
    http = FakeHttp().set(f"POST {TRON}/walletsolidity/getblockbynum", lambda _r: outcome)
    assert not run(pf.check_tron_solidity(TRON, None, 2, http)).ok


@pytest.mark.parametrize(
    "url",
    [
        "http://api.trongrid.io",
        "https://api.trongrid.io?apikey=SECRETQUERYVAL",
        "https://u:hunter2pass@api.trongrid.io",
    ],
)
def test_tron_rejects_bad_urls_so_the_key_never_travels_in_cleartext(url: str) -> None:
    http = FakeHttp()
    result = run(pf.check_tron_solidity(url, "TRONKEY-abcdef123456", 2, http))
    assert not result.ok and result.error_code == "invalid_url" and http.requests == []


# ------------------------------------------------------------------------------------------------ secret safety


def test_safe_endpoint_keeps_only_scheme_host_and_port() -> None:
    assert (
        pf.safe_endpoint("https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY")
        == "https://base-mainnet.g.alchemy.com"
    )
    assert (
        pf.safe_endpoint("https://node.example.com:8443/path?api_key=SECRETQUERYVAL#frag")
        == "https://node.example.com:8443"
    )
    assert pf.safe_endpoint("https://user:hunter2pass@host.example.com/x") == "https://host.example.com"
    assert (
        pf.safe_endpoint("wss://node.example.com/v1/SUPER_SECRET_KEY?token=SECRETQUERYVAL") == "wss://node.example.com"
    )
    assert pf.safe_endpoint("http://[::1]:8545/key") == "http://[::1]:8545"
    assert pf.safe_endpoint("https://" + "a" * 40 + ".quiknode.example/KEY") == "https://***.quiknode.example"
    assert pf.safe_endpoint("https://" + "ab12" * 6 + ".rpc.example") == "https://***.rpc.example"
    for bad in (
        "not a url",
        "",
        None,
        5,
        "file:///etc/passwd",
        "https://:80",
        "https://host:notaport/SUPER_SECRET_KEY",
    ):
        assert pf.safe_endpoint(bad) == "<invalid-url>"


def test_secret_fragments_and_scrub() -> None:
    fragments = pf.secret_fragments("https://u:hunter2pass@x.example.com/v2/SUPER_SECRET_KEY?api_key=SECRETQUERYVAL")
    assert {"u", "hunter2pass", "SUPER_SECRET_KEY", "SECRETQUERYVAL"} <= fragments
    assert pf.scrub("a SUPER_SECRET_KEY b hunter2pass", fragments) == "a *** b ***"


KEYED_URLS = {
    "--kaspa-wrpc-url": "wss://node.example.com/v1/SUPER_SECRET_KEY?token=SECRETQUERYVAL",
    "--kaspa-rest-url": "https://api.kaspa.org/SUPER_SECRET_KEY",
    "--base-rpc-url": "https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY",
    "--tron-solidity-url": "https://tron.example.com/SUPER_SECRET_KEY",
}


class LeakyHttp:
    """Every request fails with an exception whose text embeds the full keyed URL and the API key header."""

    async def __call__(self, request: Any) -> Any:
        raise RuntimeError(f"connect to {request.url} failed headers={dict(request.headers)} {request.body!r}")


async def leaky_kaspa(url: str | None, timeout_s: float) -> Any:
    raise RuntimeError(f"cannot reach {url} with key SUPER_SECRET_KEY")


@pytest.mark.parametrize("as_json", [False, True])
def test_no_secret_reaches_stdout_stderr_or_json_even_when_exceptions_embed_urls(as_json: bool) -> None:
    argv = [item for pair in KEYED_URLS.items() for item in pair]
    argv += ["--json"] if as_json else []
    code, out, err = cli(argv, http=LeakyHttp(), kaspa=leaky_kaspa, environ={"TRON_API_KEY": "TRONKEY-abcdef123456"})
    assert code == 1
    for secret in [*SECRETS, "alchemy.com/v2", "?token", "api_key"]:
        assert secret not in out and secret not in err, secret
    if as_json:
        assert json.loads(out)["ok"] is False
    assert "unexpected_error" in out and "RuntimeError" in out


def test_success_output_never_contains_the_keyed_path_or_key() -> None:
    http = FakeHttp()
    http.routes = {
        "POST https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY": http.routes[f"POST {BASE_RPC}"],
        "POST https://tron.example.com/SUPER_SECRET_KEY/walletsolidity/getblockbynum": http.routes[
            f"POST {TRON}/walletsolidity/getblockbynum"
        ],
        f"GET {KASPA_REST}/info/network": http.routes[f"GET {KASPA_REST}/info/network"],
        f"GET {KASPA_REST}/info/virtual-chain-blue-score": http.routes[
            f"GET {KASPA_REST}/info/virtual-chain-blue-score"
        ],
        f"GET {KASPA_REST}/info/kaspad": http.routes[f"GET {KASPA_REST}/info/kaspad"],
    }
    argv = [
        "--base-rpc-url",
        "https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY",
        "--tron-solidity-url",
        "https://tron.example.com/SUPER_SECRET_KEY",
        "--kaspa-wrpc-url",
        "wss://node.example.com/v1/SUPER_SECRET_KEY?token=SECRETQUERYVAL",
        "--json",
    ]
    code, out, err = cli(argv, http=http, environ={"TRON_API_KEY": "TRONKEY-abcdef123456"})
    assert code == 0, out
    assert not any(s in out + err for s in SECRETS)
    sent_to = {r.url for r in http.requests}
    assert "https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY" in sent_to  # the real URL IS used for the request


def test_secret_in_a_failing_reply_field_is_never_echoed() -> None:
    http = FakeHttp().set(
        f"GET {KASPA_REST}/info/network", lambda _r: (200, {"networkName": "kaspa-testnet-10 SUPER_SECRET_KEY"})
    )
    result = run(pf.check_kaspa_rest(KASPA_REST, 2, http))
    assert result.error_code == "wrong_network" and "SUPER_SECRET_KEY" not in json.dumps(result.as_json())


# ------------------------------------------------------------------------------------------------ CLI / config


@pytest.mark.parametrize(
    ("route", "outcome"),
    [
        (f"GET {KASPA_REST}/info/network", (200, {"networkName": "kaspa-testnet-10"})),
        (f"POST {BASE_RPC}", (200, {"jsonrpc": "2.0", "id": 1, "result": "0x14a34"})),
        (f"POST {TRON}/walletsolidity/getblockbynum", (200, {"blockID": "0" * 64})),
    ],
)
def test_any_single_http_check_failing_gives_a_non_zero_exit(route: str, outcome: Any) -> None:
    code, out, _ = cli([], http=FakeHttp().set(route, lambda _r: outcome))
    assert code == 1 and out.count("[FAIL]") == 1 and out.count("[PASS]") == 3
    assert "RESULT: FAILED (3/4 checks passed)" in out


def test_kaspa_wrpc_failing_alone_gives_a_non_zero_exit() -> None:
    code, out, _ = cli([], kaspa=kaspa_returning({**GOOD_INFO, "networkId": "testnet-10"}))
    assert code == 1 and "wrong_network" in out and out.count("[PASS]") == 3


def test_all_checks_fail_gives_a_non_zero_exit() -> None:
    code, out, _ = cli([], http=LeakyHttp(), kaspa=leaky_kaspa)
    assert code == 1 and out.count("[FAIL]") == 4 and "RESULT: FAILED (0/4" in out


def test_usage_errors_exit_2_and_help_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    for bad in (["--timeout", "0"], ["--timeout", "abc"], ["--timeout", "999"], ["--nope"]):
        assert cli(bad)[0] == 2
    assert cli(["--help"])[0] == 0
    capsys.readouterr()


def test_unreadable_env_file_exits_2_without_leaking(tmp_path: Path) -> None:
    code, out, err = cli(["--env-file", str(tmp_path / "missing.env")])
    assert code == 2 and out == "" and "cannot read the env file" in err


def test_env_file_precedence_and_only_known_keys_are_read(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.mainnet"
    env_file.write_text(
        "# comment\n"
        "DATABASE_URL=postgresql+asyncpg://kasgate:hunter2pass@postgres/db\n"
        "export KASPA_REST_URL='https://rest.file.example'\n"
        'BASE_RPC_URL="https://base.file.example/v2/SUPER_SECRET_KEY"\n'
        "TRON_SOLIDITY_URL=\n"
        "TRON_API_KEY=TRONKEY-abcdef123456\n"
        "KASPA_RPC_URL=wss://file.example/borsh\n"
    )
    assert pf.read_env_file(str(env_file)).keys() == {
        "KASPA_REST_URL",
        "BASE_RPC_URL",
        "TRON_SOLIDITY_URL",
        "TRON_API_KEY",
        "KASPA_RPC_URL",
    }
    args = pf.build_parser().parse_args(["--kaspa-rest-url", "https://rest.cli.example"])
    config = pf.resolve_config(
        args,
        {"BASE_RPC_URL": "https://base.env.example", "KASPA_REST_URL": "https://rest.env.example"},
        pf.read_env_file(str(env_file)),
    )
    assert config.kaspa_rest_url == "https://rest.cli.example"  # CLI flag beats environment beats file
    assert config.base_rpc_url == "https://base.env.example"
    assert config.kaspa_wrpc_url == "wss://file.example/borsh"  # file beats default
    assert config.tron_solidity_url == pf.DEFAULT_TRON_SOLIDITY_URL  # blank value = default
    assert config.tron_api_key == "TRONKEY-abcdef123456"
    defaults = pf.resolve_config(pf.build_parser().parse_args([]), {}, {})
    assert (defaults.kaspa_wrpc_url, defaults.kaspa_rest_url) == (None, "https://api.kaspa.org")
    assert (defaults.base_rpc_url, defaults.tron_solidity_url) == (
        "https://mainnet.base.org",
        "https://api.trongrid.io",
    )


def test_cli_env_file_run_never_prints_unrelated_secrets(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.mainnet"
    env_file.write_text(
        "DATABASE_URL=postgresql://kasgate:hunter2pass@postgres/db\nTRON_API_KEY=TRONKEY-abcdef123456\n"
    )
    http = FakeHttp()
    code, out, err = cli(["--env-file", str(env_file)], http=http)
    assert code == 0 and "hunter2pass" not in out + err and "TRONKEY" not in out + err
    tron = next(r for r in http.requests if r.url.endswith("/walletsolidity/getblockbynum"))
    assert tron.headers["TRON-PRO-API-KEY"] == "TRONKEY-abcdef123456"


def test_read_only_http_methods_and_no_redirect_following_flags() -> None:
    http = FakeHttp()
    cli([], http=http)
    assert {r.method for r in http.requests} == {"GET", "POST"}
    assert all(r.max_bytes == pf.MAX_RESPONSE_BYTES for r in http.requests)
    assert {r.url for r in http.requests if r.method == "POST"} == {BASE_RPC, f"{TRON}/walletsolidity/getblockbynum"}


def test_script_runs_as_a_standalone_executable() -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0 and "--env-file" in done.stdout and "--json" in done.stdout
    assert SCRIPT.read_text().startswith("#!/usr/bin/env python3\n")


# ------------------------------------------------------------------------------------------------ real transport


class _Handler(BaseHTTPRequestHandler):
    hits: list[str] = []  # noqa: RUF012

    def log_message(self, format: str, *args: Any) -> None:  # silence the test server
        return None

    def _reply(self) -> None:
        _Handler.hits.append(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        request_body = self.rfile.read(length) if length else b"{}"
        path = self.path.split("?")[0]
        if path.startswith("/v2/SECRETPATH12345/ok"):
            body = json.dumps({"jsonrpc": "2.0", "id": json.loads(request_body)["id"], "result": "0x2105"}).encode()
            self._send(200, body)
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/v2/SECRETPATH12345/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/big":
            self._send(200, b"{" + b" " * (pf.MAX_RESPONSE_BYTES + 1000) + b"}")
        elif path == "/big-chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for _ in range(40):
                    chunk = b"a" * 16384
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                return
        elif path == "/slow":
            time.sleep(2)
            self._send(200, b"{}")
        elif path == "/500":
            self._send(500, b"{}")
        elif path == "/garbage":
            self._send(200, b"<html>")
        else:
            self._send(404, b"{}")

    def _send(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return

    do_GET = _reply  # noqa: N815
    do_POST = _reply  # noqa: N815


@pytest.fixture
def server() -> Iterator[str]:
    _Handler.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_real_transport_success_against_loopback_server(server: str) -> None:
    result = run(pf.check_base_evm(f"{server}/v2/SECRETPATH12345/ok?key=SECRETQUERYVAL", 5))
    assert result.ok and result.endpoint == server
    assert "SECRETPATH12345" not in json.dumps(result.as_json())


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/redirect", "http_status"),
        ("/big", "response_too_large"),
        ("/big-chunked", "response_too_large"),
        ("/500", "http_status"),
        ("/garbage", "malformed_reply"),
        ("/missing", "http_status"),
    ],
)
def test_real_transport_fails_closed(server: str, path: str, code: str) -> None:
    result = run(pf.check_base_evm(f"{server}{path}", 5))
    assert not result.ok and result.error_code == code
    if path == "/redirect":
        assert _Handler.hits == ["/redirect"]  # the redirect target was never fetched


def test_real_transport_times_out(server: str) -> None:
    started = time.monotonic()
    result = run(pf.check_base_evm(f"{server}/slow", 0.5))
    assert not result.ok and result.error_code == "timeout" and time.monotonic() - started < 4


def test_real_transport_unreachable_port_is_reported_without_the_url() -> None:
    result = run(pf.check_base_evm("http://127.0.0.1:1/v2/SECRETPATH12345", 3))
    assert not result.ok and result.error_code == "unreachable"
    assert "SECRETPATH12345" not in json.dumps(result.as_json())
