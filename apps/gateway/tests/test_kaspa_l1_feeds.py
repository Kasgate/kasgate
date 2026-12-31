"""Pay-per-call Kaspa L1 and KCC-20 internal feeds and registration CLI tests."""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from kaspa import NetworkType, PrivateKey

from app.feeds import FEED_AUTH_HEADER
from app.payments import RpcUnavailableError
from tests.conftest import PAYER_KEY

GATEWAY_DIR = Path(__file__).resolve().parents[1]
REG_SCRIPT = GATEWAY_DIR.parents[1] / "scripts" / "register_kaspa_l1_apis.py"
FEED_SECRET = "test-l1-feed-secret-value-at-least-32-chars"
SAMPLE_ADDR = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
SAMPLE_TX = "a" * 64


def _load_reg_script() -> Any:
    spec = importlib.util.spec_from_file_location("register_kaspa_l1_apis", REG_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["register_kaspa_l1_apis"] = mod
    spec.loader.exec_module(mod)
    return mod


def _install_mock_inspector(
    monkeypatch: pytest.MonkeyPatch,
    *,
    utxo_fn: Any = None,
    tx_fn: Any = None,
    kcc20_fn: Any = None,
) -> tuple[type[ValueError], type[ValueError]]:
    class UnsupportedNetworkError(ValueError):
        pass

    class InvalidKaspaInputError(ValueError):
        pass

    class KaspaTxNotFoundError(LookupError):
        pass

    class KaspaUpstreamError(RuntimeError):
        pass

    @dataclass
    class _Summary:
        address: str
        network: str
        utxo_count: int
        total_sompi: int

    async def _default_utxos(
        address: str, *, engine: Any, network: str, limit: int = 100, min_confirmations: int = 0
    ) -> Any:
        return _Summary(address=address, network=network, utxo_count=2, total_sompi=120_000_000)

    async def _default_tx(tx_id: str, *, network: str, http_client: Any, engine: Any = None) -> dict[str, Any]:
        return {"tx_id": tx_id, "network": network, "inputs": [], "outputs": [], "is_accepted": True}

    async def _default_kcc20(tx_id: str, *, network: str, http_client: Any) -> dict[str, Any]:
        if network != "kaspa:testnet-10":
            raise UnsupportedNetworkError("KCC-20 decode is Testnet-10 only")
        return {"tx_id": tx_id, "network": network, "protocol": "kcc20", "op": "transfer", "tick": "KUSDT"}

    mod = types.ModuleType("app.kaspa_l1_inspector")
    mod.UnsupportedNetworkError = UnsupportedNetworkError  # type: ignore[attr-defined]
    mod.InvalidKaspaInputError = InvalidKaspaInputError  # type: ignore[attr-defined]
    mod.KaspaTxNotFoundError = KaspaTxNotFoundError  # type: ignore[attr-defined]
    mod.KaspaUpstreamError = KaspaUpstreamError  # type: ignore[attr-defined]
    mod.KaspaEngineLike = Any  # type: ignore[attr-defined]
    mod.inspect_address_utxos = utxo_fn or _default_utxos  # type: ignore[attr-defined]
    mod.decode_kaspa_tx = tx_fn or _default_tx  # type: ignore[attr-defined]
    mod.decode_kcc20_tx = kcc20_fn or _default_kcc20  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app.kaspa_l1_inspector", mod)
    return UnsupportedNetworkError, InvalidKaspaInputError


# ---------------------------------------------------------------- auth guard


@pytest.mark.parametrize(
    "path",
    [
        f"/internal/feeds/kaspa-utxos?address={SAMPLE_ADDR}",
        f"/internal/feeds/kaspa-tx-decode?tx_id={SAMPLE_TX}",
        f"/internal/feeds/kcc20-decode?tx_id={SAMPLE_TX}",
    ],
)
async def test_l1_feeds_require_feed_secret(
    client: httpx.AsyncClient,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    override_settings(feed_secret=FEED_SECRET)
    _install_mock_inspector(monkeypatch)
    assert (await client.get(path)).status_code == 404
    assert (await client.get(path, headers={FEED_AUTH_HEADER: "wrong"})).status_code == 404


# ---------------------------------------------------------------- happy paths & error mapping


async def test_kaspa_utxos_and_tx_decode_feeds(
    client: httpx.AsyncClient,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_settings(feed_secret=FEED_SECRET, kaspa_network="kaspa:testnet-10")
    _install_mock_inspector(monkeypatch)
    headers = {FEED_AUTH_HEADER: FEED_SECRET}

    utxos = await client.get(
        f"/internal/feeds/kaspa-utxos?address={SAMPLE_ADDR}&limit=50&min_confirmations=5",
        headers=headers,
    )
    assert utxos.status_code == 200, utxos.text
    assert utxos.json()["utxo_count"] == 2
    assert "fetched_at" in utxos.json()

    tx = await client.get(f"/internal/feeds/kaspa-tx-decode?tx_id={SAMPLE_TX}", headers=headers)
    assert tx.status_code == 200, tx.text
    assert tx.json()["tx_id"] == SAMPLE_TX
    assert tx.json()["is_accepted"] is True

    kcc20 = await client.get(f"/internal/feeds/kcc20-decode?tx_id={SAMPLE_TX}", headers=headers)
    assert kcc20.status_code == 200, kcc20.text
    assert kcc20.json()["tick"] == "KUSDT"


async def test_kcc20_decode_returns_404_on_mainnet(
    client: httpx.AsyncClient,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mainnet_treasury = PrivateKey(PAYER_KEY.to_string()).to_address(NetworkType.Mainnet).to_string()
    override_settings(
        feed_secret=FEED_SECRET,
        kaspa_network="kaspa:mainnet",
        kasgate_treasury_address=mainnet_treasury,
        kaspa_rpc_allow_single_node=True,
        public_base_url="https://api.kasgate.app",
        cors_origins='["https://kasgate.app"]',
        database_url="postgresql+asyncpg://kasgate:x9k2m7q4p8r5t1v3w6z0@localhost/kasgate",
        redis_url="redis://:x9k2m7q4p8r5t1v3w6z0@localhost/0",
        kaspa_rpc_url="wss://node.example.com/wrpc",
        gateway_public_hostnames='["api.kasgate.app"]',
        gateway_public_ips='["203.0.113.10"]',
    )
    _install_mock_inspector(monkeypatch)
    headers = {FEED_AUTH_HEADER: FEED_SECRET}

    # kcc20-decode MUST return 404 on Mainnet
    kcc20 = await client.get(f"/internal/feeds/kcc20-decode?tx_id={SAMPLE_TX}", headers=headers)
    assert kcc20.status_code == 404

    # kaspa-utxos and kaspa-tx-decode remain live on Mainnet
    assert (await client.get(f"/internal/feeds/kaspa-utxos?address={SAMPLE_ADDR}", headers=headers)).status_code == 200
    assert (await client.get(f"/internal/feeds/kaspa-tx-decode?tx_id={SAMPLE_TX}", headers=headers)).status_code == 200


async def test_l1_feeds_invalid_input_and_rpc_unavailable(
    client: httpx.AsyncClient,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_settings(feed_secret=FEED_SECRET, kaspa_network="kaspa:testnet-10")
    _, inv_err = _install_mock_inspector(monkeypatch)

    async def _bad_input(*args: Any, **kwargs: Any) -> Any:
        raise inv_err("invalid address checksum")

    async def _rpc_down(*args: Any, **kwargs: Any) -> Any:
        raise RpcUnavailableError("node offline")

    monkeypatch.setattr(sys.modules["app.kaspa_l1_inspector"], "inspect_address_utxos", _bad_input)
    monkeypatch.setattr(sys.modules["app.kaspa_l1_inspector"], "decode_kaspa_tx", _rpc_down)
    headers = {FEED_AUTH_HEADER: FEED_SECRET}

    r_bad = await client.get(f"/internal/feeds/kaspa-utxos?address={SAMPLE_ADDR}", headers=headers)
    assert r_bad.status_code == 422

    r_down = await client.get(f"/internal/feeds/kaspa-tx-decode?tx_id={SAMPLE_TX}", headers=headers)
    assert r_down.status_code == 503


# ---------------------------------------------------------------- registration CLI


def test_register_kaspa_l1_apis_testnet_vs_mainnet() -> None:
    mod = _load_reg_script()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _http(method: str, url: str, api_key: str, payload: dict[str, Any] | None) -> tuple[int, Any]:
        calls.append((method, url, payload))
        if method == "GET":
            return 200, [{"slug": "kaspa-utxos", "id": "ep-1"}]
        if method == "PATCH":
            return 200, {"id": "ep-1"}
        if method == "POST":
            return 201, {"id": f"ep-{payload['slug']}" if payload else "ep-new"}
        raise AssertionError(method)

    # Testnet-10 registers all 3 (1 updated, 2 created)
    tn10 = mod.register_kaspa_l1_apis(
        gateway_url="https://testnet-api.kasgate.app",
        api_key="kg_test",
        feed_secret="sec",
        network="kaspa:testnet-10",
        http_fn=_http,
    )
    assert {r["slug"]: r["action"] for r in tn10} == {
        "kaspa-utxos": "updated",
        "kaspa-tx-decode": "created",
        "kaspa-address-txs": "created",
        "kaspa-address-tx-count": "created",
        "kcc20-decode": "created",
    }

    # Mainnet skips kcc20-decode!
    calls.clear()
    mainnet = mod.register_kaspa_l1_apis(
        gateway_url="https://api.kasgate.app",
        api_key="kg_live",
        feed_secret="sec",
        network="kaspa:mainnet",
        http_fn=_http,
    )
    assert {r["slug"]: r["action"] for r in mainnet} == {
        "kaspa-utxos": "updated",
        "kaspa-tx-decode": "created",
        "kaspa-address-txs": "created",
        "kaspa-address-tx-count": "created",
        "kcc20-decode": "skipped_network",
    }
    post_slugs = [p["slug"] for m, _u, p in calls if m == "POST" and p]
    assert "kcc20-decode" not in post_slugs


async def test_upstream_http_error_returns_generic_502_without_leaking_details(
    client: httpx.AsyncClient,
    override_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_settings(feed_secret=FEED_SECRET, kaspa_network="kaspa:testnet-10")
    _install_mock_inspector(monkeypatch)
    leak = "connection refused to https://internal-explorer.example:1234/secret-path"

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError(leak)

    monkeypatch.setattr(sys.modules["app.kaspa_l1_inspector"], "decode_kaspa_tx", _boom)
    monkeypatch.setattr(sys.modules["app.kaspa_l1_inspector"], "decode_kcc20_tx", _boom)
    headers = {FEED_AUTH_HEADER: FEED_SECRET}
    for path in ("kaspa-tx-decode", "kcc20-decode"):
        res = await client.get(f"/internal/feeds/{path}?tx_id={SAMPLE_TX}", headers=headers)
        assert res.status_code == 502, res.text
        assert res.json()["detail"] == "Upstream Kaspa explorer request failed."
        assert "internal-explorer" not in res.text
        assert "secret-path" not in res.text
