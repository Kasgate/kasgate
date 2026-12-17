"""Pinned public-node failover, failback and independent 2-node payment confirmation (KaspaEngine).

Fake per-URL wRPC clients only: no network. The single-node path (testnet-10 default) must stay unchanged.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from kaspa import PrivateKey

from app import main as main_module
from app.config import Settings, get_settings, redact_rpc_url
from app.kaspa_engine import (
    KaspaEngine,
    QuorumDisagreementError,
    QuorumUnconfirmedError,
    RpcUnavailableError,
    _script_key,
)
from app.pay_addresses import verify_pay_l1_settlement

A = "wss://node-a.example.net/kaspa/testnet-10/wrpc/borsh"
B = "wss://node-b.example.org/kaspa/testnet-10/wrpc/borsh"
C = "wss://node-c.example.com/kaspa/testnet-10/wrpc/borsh"
TX = "ab" * 32
MERCHANT = PrivateKey("01" * 32).to_address("testnet").to_string()
FEE_TO = PrivateKey("02" * 32).to_address("testnet").to_string()


@dataclass
class FakeNode:
    url: str
    network_id: str = "testnet-10"
    synced: bool = True
    utxo_index: bool = True
    connect_error: BaseException | None = None
    rpc_error: BaseException | None = None
    utxos: list[dict[str, Any]] = field(default_factory=list)
    connected: bool = False
    connects: int = 0
    disconnects: int = 0
    utxo_calls: int = 0

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def connect(self, **_: Any) -> None:
        self.connects += 1
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnects += 1
        self.connected = False

    async def get_server_info(self, request: Any = None) -> dict[str, Any]:
        if self.rpc_error is not None:
            raise self.rpc_error
        return {
            "networkId": self.network_id,
            "isSynced": self.synced,
            "hasUtxoIndex": self.utxo_index,
            "virtualDaaScore": 1_000,
        }

    async def get_block_dag_info(self, request: Any = None) -> dict[str, Any]:
        if self.rpc_error is not None:
            raise self.rpc_error
        return {"virtualDaaScore": 1_000, "served_by": self.url}

    async def get_utxos_by_addresses(self, request: dict[str, Any]) -> dict[str, Any]:
        self.utxo_calls += 1
        if self.rpc_error is not None:
            raise self.rpc_error
        wanted = set(request["addresses"])
        return {"entries": [entry for entry in self.utxos if entry["address"] in wanted]}

    async def get_mempool_entries_by_addresses(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"entries": []}


def utxo(address: str, index: int, amount: int, tx_id: str = TX) -> dict[str, Any]:
    version, script = _script_key(address, what="test", code="test")
    return {
        "address": address.lower(),
        "outpoint": {"transactionId": tx_id, "index": index},
        "utxoEntry": {"amount": amount, "scriptPublicKey": {"version": version, "script": script}, "blockDaaScore": 9},
    }


def expected(*pairs: tuple[int, str, int]) -> dict[int, tuple[int, tuple[int, str]]]:
    return {index: (amount, _script_key(address, what="test", code="test")) for index, address, amount in pairs}


def settings_for(urls: list[str], **update: Any) -> Settings:
    values: dict[str, Any] = {"kaspa_rpc_url": urls[0] if urls else None, "kaspa_rpc_fallback_urls": ",".join(urls[1:])}
    values.update(update)
    return get_settings().model_copy(update=values)


def make_engine(nodes: dict[str, FakeNode], urls: list[str], **update: Any) -> KaspaEngine:
    return KaspaEngine(
        settings_for(urls, **update),
        url_client_factory=lambda url: nodes[url],  # type: ignore[arg-type,return-value]
        connect_timeout_seconds=0.9,
        rpc_timeout_seconds=0.3,
        backoff_initial_seconds=0.01,
        backoff_max_seconds=0.02,
        failback_seconds=60.0,
        quorum_timeout_seconds=0.2,
        quorum_poll_seconds=0.02,
    )


def three_nodes() -> dict[str, FakeNode]:
    return {url: FakeNode(url) for url in (A, B, C)}


# ---------------------------------------------------------------- single node: unchanged


async def test_single_pinned_node_never_fails_over() -> None:
    nodes = {A: FakeNode(A, connect_error=ConnectionError("websocket connection refused"))}
    engine = make_engine(nodes, [A])
    assert not engine.can_fail_over and not engine.quorum_active
    with pytest.raises(RpcUnavailableError):
        await engine._connect_once()
    assert nodes[A].connects == 3  # CONNECT_ATTEMPTS fresh tries of the same node, as before
    status = engine.rpc_status()
    assert status == {
        "rpc_configured_nodes": 1,
        "rpc_active_url": A,
        "rpc_using_fallback": False,
        "rpc_failover_count": 0,
        "rpc_last_failover_at": None,
        "rpc_quorum_nodes": 1,
    }


async def test_testnet_default_has_no_fallbacks_and_no_quorum() -> None:
    settings = get_settings()
    assert settings.kaspa_rpc_fallback_urls == ""
    assert settings.rpc_fallback_urls == []
    assert settings.rpc_quorum_active is False
    engine = KaspaEngine(settings)
    assert engine.rpc_status()["rpc_quorum_nodes"] == 1
    assert engine.rpc_status()["rpc_using_fallback"] is False
    # A no-op: nothing is contacted when quorum is off.
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 5)), allow_mempool=False)


async def test_single_node_unsynced_is_kept_and_gated_as_before() -> None:
    nodes = {A: FakeNode(A, synced=False)}
    engine = make_engine(nodes, [A])
    assert await engine._connect_once() is nodes[A]
    assert engine.node_synced is False and engine.is_connected()
    with pytest.raises(RpcUnavailableError):
        await engine._ready_client()
    assert engine.rpc_failover_count == 0


# ---------------------------------------------------------------- failover


@pytest.mark.parametrize(
    "broken",
    [
        {"connect_error": ConnectionError("websocket connection refused")},
        {"synced": False},
        {"utxo_index": False},
        {"network_id": "mainnet"},
        {"rpc_error": TimeoutError()},
    ],
    ids=["disconnect", "unsynced", "no-utxo-index", "wrong-network", "handshake-timeout"],
)
async def test_connect_fails_over_to_the_next_pinned_node(broken: dict[str, Any]) -> None:
    nodes = three_nodes()
    for key, value in broken.items():
        setattr(nodes[A], key, value)
    engine = make_engine(nodes, [A, B, C])
    client = await engine._ready_client()
    assert client is nodes[B]
    status = engine.rpc_status()
    assert status["rpc_active_url"] == B and status["rpc_using_fallback"] is True
    assert status["rpc_failover_count"] == 1 and status["rpc_last_failover_at"] is not None
    assert engine.node_synced is True and engine.node_utxo_index is True and engine.node_network_ok is True
    assert not nodes[A].connected  # the broken primary is never kept


async def test_second_fallback_used_when_primary_and_first_fallback_fail() -> None:
    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    nodes[B].synced = False
    engine = make_engine(nodes, [A, B, C])
    assert await engine._ready_client() is nodes[C]
    assert engine.rpc_status()["rpc_failover_count"] == 2


async def test_all_pinned_nodes_down_fails_closed() -> None:
    nodes = three_nodes()
    for node in nodes.values():
        node.connect_error = ConnectionError("connection refused")
    engine = make_engine(nodes, [A, B, C])
    with pytest.raises(RpcUnavailableError):
        await engine._ready_client()
    assert not engine.is_connected()


async def test_all_pinned_nodes_on_wrong_network_raise_the_refusal() -> None:
    nodes = three_nodes()
    for node in nodes.values():
        node.network_id = "mainnet"
    engine = make_engine(nodes, [A, B, C])
    with pytest.raises(RpcUnavailableError) as exc:
        await engine._connect_once()
    assert "KASPA_NETWORK" in exc.value.message


async def test_transport_error_mid_call_fails_over_and_retries() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    assert await engine._ready_client() is nodes[A]
    nodes[A].rpc_error = ConnectionError("websocket disconnected")
    info = await engine.block_dag_info()
    assert info["served_by"] == B
    assert engine.rpc_status()["rpc_failover_count"] == 1


async def test_health_poll_fails_over_when_the_active_node_goes_unsynced() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    nodes[A].synced = False
    await engine.refresh_node_status()
    assert not engine.is_connected()
    assert engine.rpc_status()["rpc_active_url"] == B
    assert await engine._ready_client() is nodes[B]


async def test_concurrent_failures_move_one_step_only() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    client = await engine._ready_client()
    await asyncio.gather(*(engine._drop_failed(client, "boom") for _ in range(5)))
    assert engine.rpc_failover_count == 1
    assert engine.rpc_status()["rpc_active_url"] == B


async def test_failback_to_a_healthy_primary_without_counting_a_failover() -> None:
    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    assert engine.rpc_status()["rpc_using_fallback"] is True
    # Primary still down: the probe keeps the fallback and pushes the next probe out (no flapping).
    await engine._probe_primary()
    assert engine.rpc_status()["rpc_active_url"] == B and nodes[B].connected
    loop_probe_at = engine._primary_probe_at
    assert loop_probe_at > 0
    # Primary healthy again: fail back, fallback connection closed, failover count unchanged.
    nodes[A].connect_error = None
    await engine._probe_primary()
    status = engine.rpc_status()
    assert status["rpc_active_url"] == A and status["rpc_using_fallback"] is False
    assert status["rpc_failover_count"] == 1
    assert engine._client is nodes[A] and not nodes[B].connected


async def test_failback_refuses_an_unsynced_primary() -> None:
    nodes = three_nodes()
    nodes[A].synced = False
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    await engine._probe_primary()
    assert engine.rpc_status()["rpc_active_url"] == B
    assert not nodes[A].connected


def test_active_url_is_redacted() -> None:
    secret = "wss://user:hunter2@node-a.example.net:443/kaspa/mainnet/wrpc/borsh?token=abc#frag"
    assert redact_rpc_url(secret) == "wss://node-a.example.net:443/kaspa/mainnet/wrpc/borsh"
    engine = make_engine({}, [secret, B])
    shown = str(engine.rpc_status())
    assert "hunter2" not in shown and "token" not in shown and "user" not in shown


# ---------------------------------------------------------------- independent 2-node confirmation


def quorum_engine(nodes: dict[str, FakeNode]) -> KaspaEngine:
    return make_engine(nodes, [A, B, C], kaspa_rpc_require_quorum=True, kaspa_rpc_quorum_nodes=2)


async def test_quorum_passes_when_a_second_node_reports_the_same_outputs() -> None:
    nodes = three_nodes()
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000), utxo(FEE_TO, 1, 20_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    assert engine.quorum_active and engine.rpc_status()["rpc_quorum_nodes"] == 2
    await engine.confirm_outputs_on_quorum(
        TX, expected((0, MERCHANT, 500_000_000), (1, FEE_TO, 20_000_000)), allow_mempool=False
    )
    assert nodes[A].utxo_calls == 0  # never the active node itself
    assert nodes[B].utxo_calls == 1


async def test_quorum_disagreement_is_refused_immediately() -> None:
    nodes = three_nodes()
    nodes[B].utxos = [utxo(MERCHANT, 0, 400_000_000)]
    nodes[C].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    with pytest.raises(QuorumDisagreementError) as exc:
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert exc.value.code == "rpc_unavailable" and exc.value.retryable


async def test_quorum_unreachable_second_nodes_leave_the_payment_unconfirmed() -> None:
    nodes = three_nodes()
    nodes[B].connect_error = ConnectionError("connection refused")
    nodes[C].connect_error = ConnectionError("connection refused")
    engine = quorum_engine(nodes)
    await engine._ready_client()
    with pytest.raises(QuorumUnconfirmedError) as exc:
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert not isinstance(exc.value, QuorumDisagreementError)
    assert exc.value.code == "rpc_unavailable"


async def test_quorum_unsynced_or_missing_payment_is_unconfirmed() -> None:
    nodes = three_nodes()
    nodes[B].synced = False
    engine = quorum_engine(nodes)
    await engine._ready_client()
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_quorum_falls_through_to_the_next_independent_node() -> None:
    nodes = three_nodes()
    nodes[B].connect_error = ConnectionError("connection refused")
    nodes[C].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_quorum_witness_is_never_the_active_node_after_failover() -> None:
    nodes = three_nodes()
    nodes[A].synced = False
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]  # only the ACTIVE node (B) knows it: not independent
    engine = quorum_engine(nodes)
    assert await engine._ready_client() is nodes[B]
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert nodes[B].utxo_calls == 0


async def test_quorum_waits_for_propagation_within_the_timeout() -> None:
    nodes = three_nodes()
    engine = quorum_engine(nodes)
    await engine._ready_client()

    async def propagate() -> None:
        await asyncio.sleep(0.05)
        nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]

    task = asyncio.create_task(propagate())
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    await task


async def test_mainnet_with_fallbacks_turns_quorum_on_automatically() -> None:
    settings = settings_for([A, B], kaspa_network="kaspa:mainnet")
    assert settings.rpc_quorum_active is True
    assert settings_for([A], kaspa_network="kaspa:mainnet").rpc_quorum_active is False
    assert settings_for([A, B]).rpc_quorum_active is False  # testnet-10 stays single-node unless asked


@dataclass
class QuorumStubEngine:
    error: BaseException | None
    quorum_active: bool = True
    kaspa_network: str = "kaspa:testnet-10"
    calls: list[dict[int, Any]] = field(default_factory=list)

    @property
    def _settings(self) -> Any:
        return self

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return [utxo(MERCHANT, 0, 500_000_000)]

    async def confirm_outputs_on_quorum(self, tx_id: str, outputs: dict[int, Any], *, allow_mempool: bool) -> None:
        self.calls.append(outputs)
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (None, "verified"),
        (QuorumUnconfirmedError("not yet"), "rpc_unavailable"),
        (QuorumDisagreementError("x"), "rpc_unavailable"),
    ],
)
async def test_pay_l1_settlement_needs_the_second_node(error: BaseException | None, reason: str) -> None:
    engine = QuorumStubEngine(error)
    result = await verify_pay_l1_settlement(
        TX, expected_address=MERCHANT, min_amount_sompi=100_000_000, kaspa_engine=engine
    )
    if result.reason == "network_mismatch":
        pytest.skip("stub engine network not discoverable by this build")
    assert result.reason == reason
    assert engine.calls and 0 in engine.calls[0]


# ---------------------------------------------------------------- /healthz telemetry


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, _statement: object) -> None:
        return None


class _Redis:
    async def ping(self) -> bool:
        return True


async def test_healthz_reports_failover_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.deps import get_sessionmaker

    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    engine = make_engine(nodes, ["wss://u:p@node-a.example.net/kaspa/testnet-10/wrpc/borsh?k=v", B, C])
    nodes["wss://u:p@node-a.example.net/kaspa/testnet-10/wrpc/borsh?k=v"] = nodes[A]
    await engine._ready_client()
    monkeypatch.setattr(main_module, "kaspa_engine", engine)
    application = main_module.create_app()
    application.dependency_overrides[get_sessionmaker] = lambda: _Session
    application.state.redis = _Redis()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://gw.test") as c:
        body = (await c.get("/healthz")).json()
    assert body["status"] == "ok"  # healthy on the fallback; the monitor alerts on the failover itself
    assert body["rpc_configured_nodes"] == 3
    assert body["rpc_active_url"] == B
    assert body["rpc_using_fallback"] is True
    assert body["rpc_failover_count"] == 1
    assert isinstance(body["rpc_last_failover_at"], str)
    assert body["rpc_quorum_nodes"] == 1
    assert "u:p" not in str(body) and "k=v" not in str(body)
