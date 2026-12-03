import secrets
from typing import Any

import pytest
import websockets
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.wrpc import UpstreamError, UpstreamTimeout

SECRET = secrets.token_urlsafe(32)
H = {"X-KasGate-Origin-Secret": SECRET}
HASH = "ab" * 32
ADDR = "kaspatest:qqxyz" + "q" * 55


class FakeWrpc:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        if self.error:
            raise self.error
        if method == "getServerInfo":
            return {"isSynced": True, "networkId": "testnet-10", "serverVersion": "1.0.0"}
        if method == "getBlockDagInfo":
            return {"virtualDaaScore": 42}
        if method == "getUtxosByAddresses":
            return {"entries": list(range(1500))}
        return {"ok": True}


def make(**kw: Any) -> tuple[TestClient, FakeWrpc]:
    fake = FakeWrpc()
    s = Settings(
        origin_secret=SECRET,
        kaspad_wrpc_url="ws://kaspad:18210",
        **kw,
    )
    return TestClient(create_app(s, fake)), fake


def test_info() -> None:
    c, f = make()
    r = c.get("/v1/info", headers=H)
    assert r.json() == {
        "isSynced": True,
        "virtualDaaScore": 42,
        "networkId": "testnet-10",
        "version": "1.0.0",
    }
    assert sorted(m for m, _ in f.calls) == ["getBlockDagInfo", "getServerInfo"]


def test_block_maps() -> None:
    c, f = make()
    assert c.get(f"/v1/blocks/{HASH}", headers=H).status_code == 200
    assert f.calls == [("getBlock", {"hash": HASH, "includeTransactions": True})]


@pytest.mark.parametrize("h", ["xyz", "AB" * 32, "ab" * 31])
def test_block_bad_hash(h: str) -> None:
    c, f = make()
    assert c.get(f"/v1/blocks/{h}", headers=H).status_code == 422
    assert not f.calls


def test_utxos_maps_and_caps() -> None:
    c, f = make()
    r = c.get(f"/v1/utxos/{ADDR}", headers=H)
    assert f.calls == [("getUtxosByAddresses", {"addresses": [ADDR]})]
    assert len(r.json()["entries"]) == 1000


@pytest.mark.parametrize("a", ["kaspa:" + "q" * 61, "nope", "kaspatest:INVALID" + "q" * 50])
def test_utxos_bad_address(a: str) -> None:
    c, f = make()
    assert c.get(f"/v1/utxos/{a}", headers=H).status_code == 422
    assert not f.calls


def test_mainnet_prefix() -> None:
    c, _ = make(network="mainnet")
    assert c.get(f"/v1/utxos/{ADDR}", headers=H).status_code == 422
    assert c.get("/v1/utxos/kaspa:" + "q" * 61, headers=H).status_code == 200


def test_fee_estimate() -> None:
    c, f = make()
    assert c.get("/v1/fee-estimate", headers=H).status_code == 200
    assert f.calls == [("getFeeEstimate", {})]


def test_query_params_rejected() -> None:
    c, f = make()
    assert c.get("/v1/fee-estimate?x=1", headers=H).status_code == 422
    assert not f.calls


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/admin"),
        ("GET", "/"),
        ("GET", "/v1/info/"),
        ("POST", "/v1/info"),
        ("GET", "/v1/tx/submit"),
        ("PUT", "/v1/info"),
        ("DELETE", "/v1/info"),
        ("GET", "/v1/blocks/%2e%2e/info"),
        ("GET", f"/v1/blocks%2f{HASH}"),
        ("GET", f"/v1//blocks/{HASH}"),
        ("GET", "/v1/%69nfo"),
        ("GET", "/v1/shutdown"),
        ("GET", "/v1/blocks/a/b"),
    ],
)
def test_disallowed_404(method: str, path: str) -> None:
    c, f = make(enable_tx_submit=True)
    assert c.request(method, path, headers=H).status_code == 404
    assert not f.calls


def test_websocket_refused() -> None:
    c, _ = make()
    with pytest.raises(Exception):  # noqa: B017
        with c.websocket_connect("/v1/info", headers=H):
            pass


@pytest.mark.parametrize(
    "hdr", [{}, {"X-KasGate-Origin-Secret": "wrong"}, {"X-KasGate-Origin-Secret": ""}]
)
def test_auth_401(hdr: dict[str, str]) -> None:
    c, f = make(enable_tx_submit=True)
    for method, path in [("GET", "/v1/info"), ("GET", "/nope"), ("POST", "/v1/tx/submit")]:
        r = c.request(method, path, headers=hdr)
        assert r.status_code == 401
        assert r.json() == {"error": "unauthorized"}
    assert not f.calls


def test_rate_limit_429() -> None:
    c, _ = make(rate_per_second=0.01, rate_burst=3)
    codes = [c.get("/v1/fee-estimate", headers=H).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    r = c.get("/v1/fee-estimate", headers=H)
    assert int(r.headers["Retry-After"]) >= 1
    assert r.json() == {"error": "rate_limited"}


def test_tx_bucket_separate() -> None:
    c, f = make(enable_tx_submit=True, tx_submit_rate_per_second=0.01, tx_submit_burst=1)
    assert c.post("/v1/tx/submit", headers=H, json={"a": 1}).status_code == 200
    r = c.post("/v1/tx/submit", headers=H, json={"a": 1})
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert c.get("/v1/fee-estimate", headers=H).status_code == 200
    assert f.calls[0] == ("submitTransaction", {"transaction": {"a": 1}, "allowOrphan": False})


def test_tx_submit_off_by_default() -> None:
    c, f = make()
    assert c.post("/v1/tx/submit", headers=H, json={"a": 1}).status_code == 404
    assert not f.calls
    assert Settings(origin_secret=SECRET, kaspad_wrpc_url="ws://k:1").enable_tx_submit is False


def test_tx_submit_on_validation() -> None:
    c, f = make(enable_tx_submit=True, tx_submit_burst=10, rate_burst=50)
    assert c.post("/v1/tx/submit", headers=H, content=b"not json").status_code == 422
    assert c.post("/v1/tx/submit", headers=H, json=[1]).status_code == 422
    assert (
        c.post("/v1/tx/submit", headers=H, content=b"{" + b" " * 102400 + b"}").status_code == 413
    )
    assert not f.calls


def test_upstream_errors_no_detail() -> None:
    c, f = make()
    f.error = UpstreamTimeout()
    r = c.get("/v1/fee-estimate", headers=H)
    assert (r.status_code, r.json()) == (504, {"error": "upstream_timeout"})
    f.error = UpstreamError()
    r = c.get("/v1/fee-estimate", headers=H)
    assert (r.status_code, r.json()) == (502, {"error": "upstream_error"})


def test_short_secret_rejected() -> None:
    with pytest.raises(ValueError):
        Settings(origin_secret="short", kaspad_wrpc_url="ws://k:1")


def test_rejected_is_400_without_node_text() -> None:
    from app.wrpc import UpstreamRejected

    c, f = make()
    f.error = UpstreamRejected()
    r = c.get(f"/v1/blocks/{HASH}", headers=H)
    assert (r.status_code, r.json()) == (400, {"error": "rpc_rejected"})


class _FakeWs:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    async def __aenter__(self) -> "_FakeWs":
        return self

    async def __aexit__(self, *a: object) -> None:
        return None

    async def send(self, _: str) -> None:
        return None

    async def recv(self) -> str:
        return self.reply


@pytest.mark.parametrize(
    ("reply", "exc"),
    [
        ('{"id":1,"error":{"message":"secret node text"}}', "UpstreamRejected"),
        ("not json", "UpstreamError"),
        ('["x"]', "UpstreamError"),
        ('{"id":1,"params":5}', "UpstreamError"),
    ],
)
def test_wrpc_error_split(monkeypatch: pytest.MonkeyPatch, reply: str, exc: str) -> None:
    import asyncio

    import app.wrpc as w

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _FakeWs(reply))
    client = w.WebsocketWrpcClient("ws://x:1", 1)
    with pytest.raises(getattr(w, exc)) as ei:
        asyncio.run(client.call("getFeeEstimate", {}))
    assert type(ei.value) is getattr(w, exc)


def test_wrpc_connection_failure_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import app.wrpc as w

    def refuse(*a: object, **k: object) -> _FakeWs:
        raise OSError("refused")

    monkeypatch.setattr(websockets, "connect", refuse)
    with pytest.raises(w.UpstreamError):
        asyncio.run(w.WebsocketWrpcClient("ws://x:1", 1).call("m", {}))

    class Slow(_FakeWs):
        async def recv(self) -> str:
            await asyncio.sleep(5)
            return ""

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: Slow(""))
    with pytest.raises(w.UpstreamTimeout):
        asyncio.run(w.WebsocketWrpcClient("ws://x:1", 0.05).call("m", {}))
