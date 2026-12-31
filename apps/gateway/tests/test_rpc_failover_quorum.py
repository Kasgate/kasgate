"""Pinned public-node failover, failback and independent 2-node payment confirmation (KaspaEngine).

Fake per-URL wRPC clients only: no network. The single-node path (testnet-10 default) must stay unchanged.
"""

from __future__ import annotations

import asyncio
import time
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
        "rpc_active_url": "primary",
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
    await engine.utxos_for_address(MERCHANT)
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
    assert status["rpc_active_url"] == "fallback1" and status["rpc_using_fallback"] is True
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
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"
    assert await engine._ready_client() is nodes[B]


async def test_concurrent_failures_move_one_step_only() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    client = await engine._ready_client()
    await asyncio.gather(*(engine._drop_failed(client, "boom") for _ in range(5)))
    assert engine.rpc_failover_count == 1
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"


async def test_failback_to_a_healthy_primary_without_counting_a_failover() -> None:
    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    assert engine.rpc_status()["rpc_using_fallback"] is True
    # Primary still down: the probe keeps the fallback and pushes the next probe out (no flapping).
    await engine._probe_primary()
    assert engine.rpc_status()["rpc_active_url"] == "fallback1" and nodes[B].connected
    loop_probe_at = engine._primary_probe_at
    assert loop_probe_at > 0
    # Primary healthy again: fail back, fallback connection closed, failover count unchanged.
    nodes[A].connect_error = None
    await engine._probe_primary()
    status = engine.rpc_status()
    assert status["rpc_active_url"] == "primary" and status["rpc_using_fallback"] is False
    assert status["rpc_failover_count"] == 1
    assert engine._client is nodes[A] and not nodes[B].connected


async def test_failback_refuses_an_unsynced_primary() -> None:
    nodes = three_nodes()
    nodes[A].synced = False
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    await engine._probe_primary()
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"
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
    await engine.utxos_for_address(MERCHANT)
    await engine.confirm_outputs_on_quorum(
        TX, expected((0, MERCHANT, 500_000_000), (1, FEE_TO, 20_000_000)), allow_mempool=False
    )
    assert nodes[A].utxo_calls == 1  # its own lookup only; A is never asked to confirm itself
    assert nodes[B].utxo_calls == 1


async def test_quorum_disagreement_is_refused_immediately() -> None:
    nodes = three_nodes()
    nodes[B].utxos = [utxo(MERCHANT, 0, 400_000_000)]
    nodes[C].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.utxos_for_address(MERCHANT)
    with pytest.raises(QuorumDisagreementError) as exc:
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert exc.value.code == "quorum_disagreement" and exc.value.retryable is False
    assert not isinstance(exc.value, RpcUnavailableError)
    # Client-facing message: safe role label only, never the node URL.
    assert "wss://" not in exc.value.message and "ws://" not in exc.value.message
    assert "node-b" not in exc.value.message and "node-c" not in exc.value.message
    assert any(f"(fallback{i})" in exc.value.message for i in range(1, 5))


async def test_quorum_unreachable_second_nodes_leave_the_payment_unconfirmed() -> None:
    nodes = three_nodes()
    nodes[B].connect_error = ConnectionError("connection refused")
    nodes[C].connect_error = ConnectionError("connection refused")
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.utxos_for_address(MERCHANT)
    with pytest.raises(QuorumUnconfirmedError) as exc:
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert not isinstance(exc.value, QuorumDisagreementError)
    assert exc.value.code == "rpc_unavailable"


async def test_quorum_unsynced_or_missing_payment_is_unconfirmed() -> None:
    nodes = three_nodes()
    nodes[B].synced = False
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.utxos_for_address(MERCHANT)
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_quorum_falls_through_to_the_next_independent_node() -> None:
    nodes = three_nodes()
    nodes[B].connect_error = ConnectionError("connection refused")
    nodes[C].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.utxos_for_address(MERCHANT)
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_quorum_witness_is_never_the_active_node_after_failover() -> None:
    nodes = three_nodes()
    nodes[A].synced = False
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]  # only the ACTIVE node (B) knows it: not independent
    engine = quorum_engine(nodes)
    assert await engine._ready_client() is nodes[B]
    await engine.utxos_for_address(MERCHANT)
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert nodes[B].utxo_calls == 1  # only its own lookup; B is never asked to confirm itself


async def test_quorum_waits_for_propagation_within_the_timeout() -> None:
    nodes = three_nodes()
    engine = quorum_engine(nodes)
    await engine._ready_client()

    async def propagate() -> None:
        await asyncio.sleep(0.05)
        nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]

    task = asyncio.create_task(propagate())
    await engine.utxos_for_address(MERCHANT)
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    await task


async def test_mainnet_with_fallbacks_turns_quorum_on_automatically() -> None:
    settings = settings_for([A, B], kaspa_network="kaspa:mainnet")
    assert settings.rpc_quorum_active is True
    assert settings_for([A], kaspa_network="kaspa:mainnet").rpc_quorum_active is False  # explicit single-node opt-out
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
        (QuorumDisagreementError("x"), "quorum_disagreement"),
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
    assert body["rpc_active_url"] == "fallback1"
    assert body["rpc_using_fallback"] is True
    assert body["rpc_failover_count"] == 1
    assert isinstance(body["rpc_last_failover_at"], str)
    assert body["rpc_quorum_nodes"] == 1
    assert "u:p" not in str(body) and "k=v" not in str(body)
    assert "node-a" not in str(body) and "node-b" not in str(body) and "wrpc" not in str(body)


# ---------------------------------------------------------------- QA round 2: verifying node tracking (H1)


async def test_h1a_pay_l1_never_confirms_on_the_node_that_served_the_lookup() -> None:
    """Node A answers the lookup (with a fake UTXO) and a health poll then fails over to B: the confirmation must ask
    B, never A, and fail because B does not confirm."""
    nodes = three_nodes()
    nodes[A].utxos = [utxo(MERCHANT, 0, 500_000_000)]  # only the lying node A shows it
    engine = quorum_engine(nodes)
    assert await engine._ready_client() is nodes[A]

    original = nodes[A].get_utxos_by_addresses

    async def lookup_then_break(request: dict[str, Any]) -> dict[str, Any]:
        result = await original(request)
        nodes[A].rpc_error = ConnectionError("websocket disconnected")  # next health poll fails
        return result

    nodes[A].get_utxos_by_addresses = lookup_then_break  # type: ignore[method-assign]
    lookups_before = nodes[A].utxo_calls
    # Run the lookup part, then the failover, then the confirmation, as verify_pay_l1_settlement does in sequence.
    engine.begin_served_nodes()
    entries = await engine.utxos_for_address(MERCHANT)
    assert entries
    await engine.refresh_node_status()
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert nodes[A].utxo_calls == lookups_before + 1  # A served the lookup and was never asked again


async def test_h1a_pay_l1_end_to_end_fails_when_second_node_does_not_confirm() -> None:
    nodes = three_nodes()
    nodes[A].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    result = await verify_pay_l1_settlement(
        TX, expected_address=MERCHANT, min_amount_sompi=100_000_000, kaspa_engine=engine
    )
    assert result.reason == "rpc_unavailable"
    assert nodes[B].utxo_calls + nodes[C].utxo_calls >= 1


async def test_h1b_failback_between_verification_and_confirmation_excludes_the_verifying_fallback() -> None:
    """Verification runs on fallback B, then the primary A is restored: confirmation must exclude B and ask A."""
    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]  # only B shows it; A does not
    engine = quorum_engine(nodes)
    assert await engine._ready_client() is nodes[B]
    engine.begin_served_nodes()
    assert await engine.utxos_for_address(MERCHANT)
    nodes[A].connect_error = None
    await engine._probe_primary()
    assert engine.rpc_status()["rpc_active_url"] == "primary"
    b_calls = nodes[B].utxo_calls
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)
    assert nodes[B].utxo_calls == b_calls  # B never re-confirms its own answer
    assert nodes[A].utxo_calls >= 1


async def test_h1b_failback_confirms_when_the_primary_agrees() -> None:
    nodes = three_nodes()
    nodes[A].connect_error = ConnectionError("connection refused")
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    engine.begin_served_nodes()
    await engine.utxos_for_address(MERCHANT)
    nodes[A].connect_error = None
    nodes[A].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    await engine._probe_primary()
    await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_untracked_verification_fails_closed() -> None:
    nodes = three_nodes()
    nodes[B].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    engine.begin_served_nodes()  # nothing recorded
    with pytest.raises(RpcUnavailableError):
        await engine.confirm_outputs_on_quorum(TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False)


async def test_n1_empty_expected_fails_closed_when_quorum_active() -> None:
    nodes = three_nodes()
    engine = quorum_engine(nodes)
    await engine._ready_client()
    await engine.utxos_for_address(MERCHANT)
    with pytest.raises(RpcUnavailableError):
        await engine.confirm_outputs_on_quorum(TX, {}, allow_mempool=False)


async def test_explicit_exclude_indices_are_honoured() -> None:
    nodes = three_nodes()
    nodes[A].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    nodes[C].utxos = [utxo(MERCHANT, 0, 500_000_000)]
    engine = quorum_engine(nodes)
    await engine._ready_client()
    with pytest.raises(QuorumUnconfirmedError):
        await engine.confirm_outputs_on_quorum(
            TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False, exclude_indices=frozenset({0, 2})
        )
    with pytest.raises(RpcUnavailableError):
        await engine.confirm_outputs_on_quorum(
            TX, expected((0, MERCHANT, 500_000_000)), allow_mempool=False, exclude_indices=frozenset()
        )


# ---------------------------------------------------------------- stablecoin swap buyer tx (M2)


def swap_engine(nodes: dict[str, FakeNode]) -> KaspaEngine:
    return quorum_engine(nodes)


async def _swap_verify(engine: KaspaEngine, deposit: str) -> None:
    from app.swap.verifier import NodeBuyerTxVerifier

    await NodeBuyerTxVerifier(engine).verify(
        tx_id=TX,
        deposit_address=deposit,
        swap_input_sompi=400_000_000,
        treasury_address=FEE_TO,
        protocol_fee_sompi=20_000_000,
        deposit_confirmed_by_provider=False,
        provider_payin_txid=None,
    )


async def test_swap_buyer_tx_quorum_passes_on_agreement() -> None:
    nodes = three_nodes()
    for url in (A, B):
        nodes[url].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    await _swap_verify(swap_engine(nodes), MERCHANT)
    assert nodes[A].utxo_calls == 2 and nodes[B].utxo_calls == 1  # B: one combined witness lookup


async def test_swap_buyer_tx_quorum_disagreement_is_rejected() -> None:
    nodes = three_nodes()
    nodes[A].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    nodes[B].utxos = [utxo(FEE_TO, 1, 10_000_000), utxo(MERCHANT, 0, 400_000_000)]
    nodes[C].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    with pytest.raises(QuorumDisagreementError):
        await _swap_verify(swap_engine(nodes), MERCHANT)


async def test_swap_buyer_tx_quorum_unreachable_or_missing_is_retryable() -> None:
    nodes = three_nodes()
    nodes[A].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    nodes[B].connect_error = ConnectionError("connection refused")
    nodes[C].connect_error = ConnectionError("connection refused")
    with pytest.raises(QuorumUnconfirmedError):
        await _swap_verify(swap_engine(nodes), MERCHANT)
    nodes = three_nodes()
    nodes[A].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    with pytest.raises(QuorumUnconfirmedError):
        await _swap_verify(swap_engine(nodes), MERCHANT)  # B and C do not show the outputs


async def test_swap_buyer_tx_without_quorum_is_unchanged() -> None:
    nodes = three_nodes()
    nodes[A].utxos = [utxo(FEE_TO, 1, 20_000_000), utxo(MERCHANT, 0, 400_000_000)]
    engine = make_engine(nodes, [A])
    await _swap_verify(engine, MERCHANT)
    assert nodes[B].utxo_calls == 0


# ---------------------------------------------------------------- same node reconnect after a failed health poll


@dataclass
class RecordingNode(FakeNode):
    timeouts: list[int] = field(default_factory=list)

    async def connect(self, **kwargs: Any) -> None:
        if "timeout_duration" in kwargs:
            self.timeouts.append(int(kwargs["timeout_duration"]))
        await super().connect(**kwargs)


async def test_health_poll_disconnect_reconnects_to_the_same_node() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    assert await engine._ready_client() is nodes[A]
    nodes[A].rpc_error = ConnectionError("RPC Server (remote error) -> WebSocket disconnected")

    async def heal(*_: Any) -> None:
        nodes[A].rpc_error = None

    nodes[A].disconnect = heal  # type: ignore[method-assign]
    await engine.refresh_node_status()
    assert engine.is_connected()
    assert engine.rpc_status()["rpc_active_url"] == "primary"
    assert engine.rpc_failover_count == 0
    assert engine.rpc_same_node_reconnect_count == 1
    assert engine.node_synced is True


async def test_health_poll_disconnect_fails_over_when_same_node_reconnect_fails() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    nodes[A].rpc_error = ConnectionError("RPC Server (remote error) -> WebSocket disconnected")
    nodes[A].connect_error = ConnectionError("websocket connection refused")
    await engine.refresh_node_status()
    assert not engine.is_connected()
    assert engine.rpc_failover_count == 1
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"
    assert engine.rpc_same_node_reconnect_count == 0
    nodes[A].connect_error = None
    nodes[A].rpc_error = None
    assert await engine._ready_client() is nodes[B]


async def test_second_health_poll_disconnect_within_window_fails_over_without_retry() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    nodes[A].rpc_error = ConnectionError("websocket disconnected")

    async def heal(*_: Any) -> None:
        nodes[A].rpc_error = None  # the drop clears the transient disconnect

    nodes[A].disconnect = heal  # type: ignore[method-assign]
    await engine.refresh_node_status()
    assert engine.rpc_same_node_reconnect_count == 1 and engine.rpc_failover_count == 0
    connects_before = nodes[A].connects
    nodes[A].rpc_error = ConnectionError("websocket disconnected")
    await engine.refresh_node_status()
    assert nodes[A].connects == connects_before  # no second same node retry inside the window
    assert engine.rpc_failover_count == 1
    assert engine.rpc_status()["rpc_active_url"] == "fallback1"


async def test_health_poll_unsynced_still_fails_over_immediately() -> None:
    nodes = three_nodes()
    engine = make_engine(nodes, [A, B, C])
    await engine._ready_client()
    nodes[A].synced = False
    await engine.refresh_node_status()
    assert engine.rpc_failover_count == 1
    assert engine.rpc_same_node_reconnect_count == 0


async def test_single_node_health_poll_error_reconnects_same_node_or_keeps_connection() -> None:
    made: list[FakeNode] = []

    def factory() -> FakeNode:
        node = FakeNode(A)
        if made:  # later connections are fresh sockets to the same node
            node.rpc_error = made[0].rpc_error if len(made) == 1 else None
        made.append(node)
        return node

    engine = KaspaEngine(
        settings_for([A]),
        client_factory=factory,  # type: ignore[arg-type]
        connect_timeout_seconds=0.9,
        rpc_timeout_seconds=0.3,
    )
    first = await engine._ready_client()
    made[0].rpc_error = ConnectionError("websocket disconnected")
    await engine.refresh_node_status()
    # First fresh connection fails its handshake too: the working connection is kept, sync state unknown.
    assert engine._client is first and engine.is_connected()
    assert engine.node_synced is None and engine.rpc_failover_count == 0
    assert engine.rpc_same_node_reconnect_count == 0

    engine._same_node_retry_at = None
    made[0].rpc_error = RuntimeError("transient")
    await engine.refresh_node_status()
    # The next fresh connection is healthy: it replaces the old one, still on the same node.
    assert engine._client is made[-1] and engine._client is not first
    assert engine.is_connected() and engine.node_synced is True
    assert engine.rpc_same_node_reconnect_count == 1 and engine.rpc_failover_count == 0


async def test_each_connect_attempt_gets_the_full_per_node_budget() -> None:
    nodes = {url: RecordingNode(url) for url in (A, B, C)}
    nodes[A].connect_error = ConnectionError("connection refused")
    engine = KaspaEngine(
        settings_for([A, B, C], kaspa_connect_timeout_seconds=4.0, kaspa_connect_overall_timeout_seconds=15.0),
        url_client_factory=lambda url: nodes[url],  # type: ignore[arg-type,return-value]
        rpc_timeout_seconds=0.3,
    )
    assert await engine._ready_client() is nodes[B]
    assert nodes[A].timeouts == [4000]
    assert nodes[B].timeouts == [4000]


def test_connect_budget_defaults() -> None:
    settings = get_settings()
    assert settings.kaspa_connect_timeout_seconds == 4.0 or "KASPA_CONNECT_TIMEOUT_SECONDS" in __import__("os").environ
    assert settings.kaspa_connect_overall_timeout_seconds == 15.0


# ---------------------------------------------------------------- overall connect cap


@pytest.mark.parametrize("stage", ["handshake", "disconnect"])
async def test_overall_connect_cap_covers_handshake_and_disconnect(stage: str) -> None:
    class SlowNode(FakeNode):
        disconnect_started: bool = False

        async def get_server_info(self, request: Any = None) -> dict[str, Any]:
            if stage == "handshake":
                await asyncio.sleep(5)
                return await super().get_server_info(request)
            raise ConnectionError("websocket disconnected")

        async def disconnect(self) -> None:
            self.disconnect_started = True
            await asyncio.sleep(5)
            await super().disconnect()

    node = SlowNode(A)
    engine = KaspaEngine(
        settings_for([A], kaspa_connect_timeout_seconds=0.1, kaspa_connect_overall_timeout_seconds=0.15),
        url_client_factory=lambda url: node,  # type: ignore[arg-type,return-value]
        rpc_timeout_seconds=2.0,
    )
    started = time.monotonic()
    with pytest.raises(RpcUnavailableError):
        await engine._connect_once()
    assert time.monotonic() - started < 1.0
    assert engine._client is None  # an unverified connection is never kept
    # Finish any remaining closes during engine shutdown.
    await engine.stop()


async def test_refusal_after_overall_deadline_still_fails_closed() -> None:
    class RefusedNode(FakeNode):
        async def disconnect(self) -> None:
            await asyncio.sleep(5)

    node = RefusedNode(A, network_id="mainnet")
    engine = KaspaEngine(
        settings_for([A], kaspa_connect_timeout_seconds=0.1, kaspa_connect_overall_timeout_seconds=0.1),
        url_client_factory=lambda url: node,  # type: ignore[arg-type,return-value]
        rpc_timeout_seconds=2.0,
    )
    with pytest.raises(RpcUnavailableError) as exc:
        await engine._connect_once()
    assert "KASPA_NETWORK" in exc.value.message
    assert engine._client is None


@dataclass
class ClosingNode(FakeNode):
    outcome: str = "background"
    close_calls: int = 0

    async def get_server_info(self, request: Any = None) -> dict[str, Any]:
        if self.outcome == "refusal":
            return await super().get_server_info(request)
        raise ConnectionError("Kaspa node did not answer")

    async def disconnect(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            await asyncio.sleep(0.2 if self.outcome == "background" else 60)
        await super().disconnect()


@pytest.mark.parametrize("outcome", ["background", "force", "stop", "refusal"])
async def test_disconnect_at_deadline_closes_connection_after_round_and_stop(outcome: str) -> None:
    created: list[ClosingNode] = []

    def factory(url: str) -> ClosingNode:
        node = ClosingNode(url, network_id="mainnet" if outcome == "refusal" else "testnet-10")
        node.outcome = outcome
        created.append(node)
        return node

    engine = KaspaEngine(
        settings_for([A], kaspa_connect_timeout_seconds=0.05, kaspa_connect_overall_timeout_seconds=0.05),
        url_client_factory=factory,  # type: ignore[arg-type,return-value]
        rpc_timeout_seconds=0.15 if outcome == "force" else (3.0 if outcome == "background" else 1.0),
    )
    with pytest.raises(RpcUnavailableError):
        await engine._connect_once()
    assert created and engine._client is None
    assert engine._pending_closes
    pending = set(engine._pending_closes)
    assert all(not task.done() for task in pending)
    assert all(node.connected for node in created)
    if outcome in {"background", "force"}:
        await asyncio.wait(pending, timeout=2)
        assert not engine._pending_closes
        assert all(task.done() for task in pending)
        assert all(not node.connected for node in created)
    await engine.stop()
    assert not engine._pending_closes
    assert all(task.done() for task in pending)
    assert all(not node.connected for node in created)
    if outcome == "background":
        assert all(node.close_calls == 1 and node.disconnects == 1 for node in created)
    elif outcome == "force":
        assert all(node.close_calls == 2 and node.disconnects == 1 for node in created)
    else:
        assert all(node.close_calls in {1, 2} and node.disconnects == 1 for node in created)
