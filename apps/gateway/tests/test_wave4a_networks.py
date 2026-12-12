"""Wave 4A PR-4A-2: network-parameterized covenants / channels (mainnet gated off) and the node network guard.

Dual-network vectors: the same keys and treasury key compile to DIFFERENT scripts, P2SH addresses (kaspa: vs
kaspatest:) and digests on 0x01 (mainnet) and 0x02 (testnet-10). Mainnet stays disabled unless explicitly enabled:
pure helpers need mainnet_enabled=True, runtime callers need the covenants_mainnet_enabled / env opt-in.
"""

import asyncio
import hashlib
import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi import FastAPI
from kaspa import PrivateKey

from app import covenants as cov
from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels import covenant as channel_covenant
from app.channels.errors import VoucherRejected
from app.channels.params import assert_channels_allowed, channel_network_byte, channel_params
from app.channels.payment import ChannelSnapshot, VoucherIn, check_voucher
from app.channels.voucher import ChannelNetwork, voucher_digest
from app.channels.watcher import _address as watcher_address
from app.config import get_settings
from app.covenants import _common
from app.covenants_router import (
    get_covenants_mainnet_enabled,
    get_covenants_network,
    get_covenants_treasury,
    registration_digest_streaming,
)
from app.covenants_router import router as covenants_router
from app.deps import get_redis
from app.kaspa_engine import (
    KaspaEngine,
    NodeNetworkMismatchError,
    NodeNotSyncedError,
    NodeNoUtxoIndexError,
    RpcUnavailableError,
    normalize_node_network_id,
)

TREASURY_KEY = PrivateKey("07" * 32)
TN_TREASURY = TREASURY_KEY.to_address("testnet").to_string()
MAIN_TREASURY = TREASURY_KEY.to_address("mainnet").to_string()
MERCHANT_KEY = PrivateKey("09" * 32)
BUYER_SECRET = bytes.fromhex("11" * 32)
SELLER_SECRET = bytes.fromhex("22" * 32)
BUYER = public_key_from_secret(BUYER_SECRET)
SELLER = public_key_from_secret(SELLER_SECRET)
COV_ID = hashlib.sha256(b"wave4a-covenant").digest()
EPOCH = hashlib.sha256(b"epoch").digest()
PAYLOAD = hashlib.sha256(b"payload").digest()
CHANNEL_PIN = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"


@pytest.fixture(autouse=True)
def _no_mainnet_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_common.MAINNET_ENABLED_ENV, raising=False)


# ---------------------------------------------------------------- network registry and gates


def test_network_registry() -> None:
    assert (cov.TESTNET_10.network_byte, cov.TESTNET_10.address_prefix, cov.TESTNET_10.name) == (
        b"\x02",
        "kaspatest",
        "testnet-10",
    )
    assert (cov.MAINNET.network_byte, cov.MAINNET.address_prefix, cov.MAINNET.name) == (b"\x01", "kaspa", "mainnet")
    for spec in (2, b"\x02", "kaspa:testnet-10", "testnet-10", "testnet", cov.TESTNET_10):
        assert cov.resolve_network(spec) is cov.TESTNET_10
    for spec in (1, b"\x01", "kaspa:mainnet", "mainnet", cov.MAINNET):
        assert cov.resolve_network(spec) is cov.MAINNET
    for bad in (True, False, None, 0, 3, b"\x02\x00", "testnet-11", "kaspa:testnet-11", ""):
        with pytest.raises(cov.CovenantError) as exc:
            cov.resolve_network(bad)
        assert exc.value.code == "wrong_network"


@pytest.mark.parametrize("spec", [1, b"\x01", "kaspa:mainnet", "mainnet"])
def test_pure_helpers_refuse_mainnet_unless_explicit(spec: object) -> None:
    for gate in (False, None, 1, "true"):
        with pytest.raises(cov.CovenantError) as exc:
            cov.network_for(spec, mainnet_enabled=gate)  # type: ignore[arg-type]
        assert exc.value.code == "wrong_network"
    assert cov.require_network(spec, mainnet_enabled=True) == b"\x01"
    assert cov.require_network(2) == cov.require_tn10(2) == b"\x02"
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.require_tn10(spec)  # the legacy TN10-only check never accepts mainnet


@dataclass
class _Settings:
    covenants_mainnet_enabled: Any = None


def test_runtime_gate_default_off_env_and_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cov.mainnet_runtime_enabled() is False
    assert cov.runtime_network("kaspa:testnet-10") is cov.TESTNET_10
    with pytest.raises(cov.CovenantError) as exc:
        cov.runtime_network("kaspa:mainnet")
    assert exc.value.code == "mainnet_disabled"
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.runtime_network("kaspa:testnet-11")
    for value in ("0", "false", "no", "", "maybe"):
        monkeypatch.setenv(cov.MAINNET_ENABLED_ENV, value)
        assert cov.mainnet_runtime_enabled() is False
    for value in ("1", "true", "YES", " on "):
        monkeypatch.setenv(cov.MAINNET_ENABLED_ENV, value)
        assert cov.mainnet_runtime_enabled() is True
    assert cov.runtime_network("kaspa:mainnet") is cov.MAINNET
    # An explicit boolean setting wins over the env fallback (either way); a non-bool value is ignored.
    assert cov.mainnet_runtime_enabled(_Settings(False)) is False
    monkeypatch.delenv(cov.MAINNET_ENABLED_ENV)
    assert cov.mainnet_runtime_enabled(_Settings(True)) is True
    assert cov.mainnet_runtime_enabled(_Settings("true")) is False
    assert cov.runtime_network("kaspa:mainnet", settings=_Settings(True)) is cov.MAINNET
    # The real gateway settings do not define the flag (config.py untouched): default off.
    assert getattr(get_settings(), cov.MAINNET_ENABLED_SETTING, None) is None
    assert cov.mainnet_runtime_enabled(get_settings()) is False


# ---------------------------------------------------------------- dual-network covenant vectors


def _vectors(network: object, treasury: str, *, mainnet_enabled: bool) -> dict[str, Any]:
    gate = {"network": network, "mainnet_enabled": mainnet_enabled}
    return {
        "streaming_spk": cov.streaming_vault_script_public_key(BUYER, SELLER, treasury, **gate),
        "streaming_address": cov.streaming_vault_address(BUYER, SELLER, treasury, **gate),
        "staking_spk": cov.staking_vault_script_public_key(BUYER, treasury, **gate),
        "staking_address": cov.staking_vault_address(BUYER, treasury, **gate),
        "voucher_spk": cov.voucher_script_public_key(BUYER, SELLER, treasury, **gate),
        "voucher_address": cov.voucher_address(BUYER, SELLER, treasury, **gate),
        "batch_digest": cov.batch_voucher_digest(network, COV_ID, 1, 1, 50_000_000, mainnet_enabled=mainnet_enabled),
        "equivocation_digest": cov.equivocation_digest(
            network, COV_ID, EPOCH, PAYLOAD, mainnet_enabled=mainnet_enabled
        ),
        "transfer_digest": cov.transfer_digest(
            network, COV_ID, BUYER, SELLER, 100_000_000, mainnet_enabled=mainnet_enabled
        ),
        "redemption_digest": cov.redemption_digest(
            network, COV_ID, BUYER, 1, 100_000_000, mainnet_enabled=mainnet_enabled
        ),
        "slash_spk": cov.slash_script_public_key(treasury, network, mainnet_enabled=mainnet_enabled),
    }


def test_dual_network_covenant_vectors_are_distinct() -> None:
    tn = _vectors(2, TN_TREASURY, mainnet_enabled=False)
    main = _vectors(1, MAIN_TREASURY, mainnet_enabled=True)
    # TN10 defaults are unchanged by the parameterization.
    assert tn["streaming_address"] == cov.streaming_vault_address(BUYER, SELLER, TN_TREASURY)
    assert tn["staking_address"] == cov.staking_vault_address(BUYER, TN_TREASURY)
    assert tn["voucher_address"] == cov.voucher_address(BUYER, SELLER, TN_TREASURY)
    assert tn["batch_digest"] == cov.batch_voucher_digest("kaspa:testnet-10", COV_ID, 1, 1, 50_000_000)
    for name in ("streaming", "staking", "voucher"):
        assert tn[f"{name}_address"].startswith("kaspatest:")
        assert main[f"{name}_address"].startswith("kaspa:") and not main[f"{name}_address"].startswith("kaspatest:")
        # Different script hash, not just a different prefix: the network byte is a constructor argument.
        assert tn[f"{name}_spk"] != main[f"{name}_spk"]
        assert tn[f"{name}_address"].split(":", 1)[1] != main[f"{name}_address"].split(":", 1)[1]
    for name in ("batch_digest", "equivocation_digest", "transfer_digest", "redemption_digest"):
        assert len(main[name]) == 32 and tn[name] != main[name]
    # Same treasury key on both networks: identical SPK (address encoding differs only by prefix).
    assert tn["slash_spk"] == main["slash_spk"] == cov.tn10_slash_script_public_key(TN_TREASURY)


def test_mainnet_compile_refused_by_default_and_prefix_bound() -> None:
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.streaming_vault_address(BUYER, SELLER, MAIN_TREASURY, network=1)
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.staking_vault_address(BUYER, MAIN_TREASURY, network="kaspa:mainnet")
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.voucher_address(BUYER, SELLER, MAIN_TREASURY, network=b"\x01")
    # A treasury must carry the prefix of the network it is compiled for.
    with pytest.raises(cov.CovenantError, match="bad_address"):
        cov.streaming_vault_address(BUYER, SELLER, TN_TREASURY, network=1, mainnet_enabled=True)
    with pytest.raises(cov.CovenantError, match="bad_address"):
        cov.streaming_vault_address(BUYER, SELLER, MAIN_TREASURY)


def test_mainnet_signatures_verify_only_on_mainnet() -> None:
    sig = cov.sign_streaming_batch_voucher(
        BUYER_SECRET,
        network=1,
        covenant_id=COV_ID,
        sequence=1,
        batch_calls=1,
        settled_sompi=50_000_000,
        mainnet_enabled=True,
    )
    kwargs: dict[str, Any] = {
        "covenant_id": COV_ID,
        "buyer_pubkey": BUYER,
        "sequence": 1,
        "batch_calls": 1,
        "settled_sompi": 50_000_000,
        "signature": sig,
    }
    assert cov.verify_streaming_batch_voucher(network=1, mainnet_enabled=True, **kwargs).sequence == 1
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.verify_streaming_batch_voucher(network=1, **kwargs)
    with pytest.raises(cov.CovenantError, match="bad_signature"):  # a mainnet voucher never verifies on TN10
        cov.verify_streaming_batch_voucher(network=2, **kwargs)


def test_covenant_params_per_network() -> None:
    tn = cov.get_covenant_params()
    assert tn is cov.get_covenant_params("kaspa:testnet-10")
    assert (tn.network, tn.address_prefix, tn.network_byte) == ("kaspa:testnet-10", "kaspatest", 2)
    with pytest.raises(cov.CovenantError, match="wrong_network"):
        cov.get_covenant_params(cov.MAINNET)
    main = cov.get_covenant_params(cov.MAINNET, mainnet_enabled=True)
    assert (main.network, main.address_prefix, main.network_byte) == ("kaspa:mainnet", "kaspa", 1)
    # Fee constants and contract pins are network-independent (1.5% / 0.2 KAS floor unchanged).
    assert main.model_dump(exclude={"network", "address_prefix", "network_byte"}) == tn.model_dump(
        exclude={"network", "address_prefix", "network_byte"}
    )
    assert (tn.fee_per_mille, tn.min_out_sompi) == (15, 20_000_000)


# ---------------------------------------------------------------- channels


def test_channel_pin_and_dual_network_scripts() -> None:
    assert channel_covenant.SOURCE_SHA256 == CHANNEL_PIN
    assert hashlib.sha256(channel_covenant.SOURCE_PATH.read_bytes()).hexdigest() == CHANNEL_PIN
    merchant = bytes.fromhex(MERCHANT_KEY.to_public_key().to_x_only_public_key().to_string())
    tn = channel_covenant.redeem_script(BUYER, merchant, TN_TREASURY, channel_covenant.TIMEOUT_DAA)
    assert tn == channel_covenant.redeem_script(BUYER, merchant, TN_TREASURY, channel_covenant.TIMEOUT_DAA, 0x02)
    main = channel_covenant.redeem_script(BUYER, merchant, MAIN_TREASURY, channel_covenant.TIMEOUT_DAA, 0x01)
    assert tn != main
    tn_address, main_address = channel_covenant.p2sh_address(tn), channel_covenant.p2sh_address(main, 0x01)
    assert tn_address.startswith("kaspatest:") and main_address.startswith("kaspa:")
    assert channel_covenant.p2sh_script_public_key(tn) != channel_covenant.p2sh_script_public_key(main)
    spk = channel_covenant.p2sh_script_public_key(main).hex()
    assert watcher_address(spk, 0x01) == main_address
    assert watcher_address(channel_covenant.p2sh_script_public_key(tn).hex()) == tn_address
    for bad in (0, 3, True, "mainnet"):
        with pytest.raises(ValueError, match="channel network"):
            channel_covenant.redeem_script(BUYER, merchant, TN_TREASURY, 1, bad)  # type: ignore[arg-type]
    digests = {
        net: voucher_digest(net, COV_ID, 1, 50_000_000) for net in (ChannelNetwork.MAINNET, ChannelNetwork.TESTNET_10)
    }
    assert digests[ChannelNetwork.MAINNET] != digests[ChannelNetwork.TESTNET_10]


@dataclass
class _ChannelSettings:
    kaspa_network: str = "kaspa:testnet-10"
    kasgate_treasury_address: str = TN_TREASURY
    channels_enabled: bool = True
    covenants_mainnet_enabled: Any = None


@dataclass
class _Endpoint:
    slug: str = "weather"
    price_sompi: int | None = 100_000_000
    channel_price_sompi: int | None = None


def test_channel_runtime_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    tn = _ChannelSettings()
    assert channel_network_byte(tn) == 0x02
    out = channel_params(_Endpoint(), MERCHANT_KEY.to_address("testnet").to_string(), tn)
    assert out.network == "testnet-10"
    mainnet = _ChannelSettings(kaspa_network="kaspa:mainnet", kasgate_treasury_address=MAIN_TREASURY)
    assert channel_network_byte(mainnet) is None
    with pytest.raises(RuntimeError, match="testnet-10 only"):
        assert_channels_allowed(mainnet)
    with pytest.raises(Exception, match="channels_disabled|not enabled"):
        channel_params(_Endpoint(), MERCHANT_KEY.to_address("mainnet").to_string(), mainnet)
    enabled = _ChannelSettings(
        kaspa_network="kaspa:mainnet", kasgate_treasury_address=MAIN_TREASURY, covenants_mainnet_enabled=True
    )
    assert channel_network_byte(enabled) == 0x01
    assert_channels_allowed(enabled)
    with pytest.raises(RuntimeError, match="valid kaspa: KASGATE_TREASURY_ADDRESS"):
        assert_channels_allowed(
            _ChannelSettings(kaspa_network="kaspa:mainnet", covenants_mainnet_enabled=True)  # kaspatest treasury
        )
    params = channel_params(_Endpoint(), MERCHANT_KEY.to_address("mainnet").to_string(), enabled)
    assert params.network == "mainnet"
    assert params.merchant_pubkey == MERCHANT_KEY.to_public_key().to_x_only_public_key().to_string()
    monkeypatch.setenv(cov.MAINNET_ENABLED_ENV, "1")
    assert channel_network_byte(mainnet) == 0x01
    assert channel_network_byte(_ChannelSettings(kaspa_network="kaspa:testnet-11")) is None


# ---------------------------------------------------------------- covenants router gate


def _router_app(network: str, *, mainnet_enabled: bool | None, treasury: str) -> FastAPI:
    application = FastAPI()
    application.include_router(covenants_router)
    redis = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    application.dependency_overrides[get_redis] = lambda: redis
    application.dependency_overrides[get_covenants_network] = lambda: network
    application.dependency_overrides[get_covenants_treasury] = lambda: treasury
    if mainnet_enabled is not None:
        application.dependency_overrides[get_covenants_mainnet_enabled] = lambda: mainnet_enabled
    return application


async def _get(application: FastAPI, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


async def test_router_refuses_mainnet_by_default() -> None:
    for enabled in (None, False):
        response = await _get(
            _router_app("kaspa:mainnet", mainnet_enabled=enabled, treasury=MAIN_TREASURY), "/v1/covenants/params"
        )
        assert response.status_code == 403
        assert response.json()["error"] == "covenants_testnet_only"
        assert "mainnet is disabled" in response.json()["message"]
    tn = await _get(_router_app("kaspa:testnet-10", mainnet_enabled=None, treasury=TN_TREASURY), "/v1/covenants/params")
    assert tn.status_code == 200
    body = tn.json()
    assert (body["network"], body["mainnet_enabled"], body["network_byte"], body["address_prefix"]) == (
        "kaspa:testnet-10",
        False,
        2,
        "kaspatest",
    )


async def test_router_serves_mainnet_only_when_enabled() -> None:
    application = _router_app("kaspa:mainnet", mainnet_enabled=True, treasury=MAIN_TREASURY)
    response = await _get(application, "/v1/covenants/params")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["network"], body["mainnet_enabled"], body["network_byte"], body["address_prefix"]) == (
        "kaspa:mainnet",
        True,
        1,
        "kaspa",
    )
    assert body["staking"]["slash_spk"] == cov.slash_script_public_key(MAIN_TREASURY, 1, mainnet_enabled=True).hex()
    # Registration on the gated-on mainnet signs the 0x01 registration digest and yields a kaspa: vault address.
    capacity = 1_000_000_000
    digest = registration_digest_streaming(COV_ID, BUYER, SELLER, capacity, network=b"\x01")
    assert digest != registration_digest_streaming(COV_ID, BUYER, SELLER, capacity)
    body_json = {
        "buyer_pubkey": BUYER.hex(),
        "seller_pubkey": SELLER.hex(),
        "covenant_id": COV_ID.hex(),
        "capacity_sompi": capacity,
        "buyer_sig": sign_schnorr(digest, BUYER_SECRET, bytes(32)).hex(),
    }
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/covenants/streaming/register", json=body_json)
        assert created.status_code == 201, created.text
        vault = created.json()
        assert vault["network"] == "kaspa:mainnet"
        assert vault["vault_address"] == cov.streaming_vault_address(
            BUYER, SELLER, MAIN_TREASURY, network=1, mainnet_enabled=True
        )
        assert vault["vault_address"].startswith("kaspa:")
        # A TN10 registration signature (0x02 digest) is rejected on mainnet.
        tn_sig = sign_schnorr(registration_digest_streaming(COV_ID, BUYER, SELLER, capacity), BUYER_SECRET, bytes(32))
        other = dict(body_json, covenant_id=hashlib.sha256(b"other").hexdigest(), buyer_sig=tn_sig.hex())
        rejected = await client.post("/v1/covenants/streaming/register", json=other)
        assert rejected.status_code == 401


# ---------------------------------------------------------------- node network / sync guard


MISSING = object()
"""Sentinel: the field is absent from the get_server_info answer."""
BAD_BOOLS = [False, None, "true", 1, MISSING]
BAD_BOOL_IDS = ["false", "none", "str", "int", "missing"]


@dataclass
class NodeClient:
    network_id: object = "testnet-10"
    synced: object = True
    utxo_index: object = True
    daa: object = 123_456_789
    info_error: BaseException | None = None
    connected: bool = False
    connect_calls: int = 0
    disconnect_calls: int = 0
    info_calls: int = 0
    events: list[str] = field(default_factory=list)

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def connect(self, **_: Any) -> None:
        self.connect_calls += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False

    async def get_server_info(self, request: Any = None) -> dict[str, Any]:
        self.info_calls += 1
        if self.info_error is not None:
            raise self.info_error
        info: dict[str, Any] = {
            "rpcApiVersion": 1,
            "rpcApiRevision": 0,
            "serverVersion": "2.1.0",
            "networkId": self.network_id,
            "hasUtxoIndex": self.utxo_index,
            "isSynced": self.synced,
            "virtualDaaScore": self.daa,
        }
        return {key: value for key, value in info.items() if value is not MISSING}

    async def get_block_dag_info(self, request: Any = None) -> dict[str, Any]:
        return {"virtualDaaScore": 1}


def _engine(client: NodeClient, network: str = "kaspa:testnet-10") -> KaspaEngine:
    settings = get_settings().model_copy(update={"kaspa_network": network})
    return KaspaEngine(
        settings,
        client_factory=lambda: client,  # type: ignore[arg-type,return-value]
        connect_timeout_seconds=0.6,
        rpc_timeout_seconds=0.5,
        backoff_initial_seconds=0.01,
        backoff_max_seconds=0.02,
    )


def test_normalize_node_network_id() -> None:
    assert normalize_node_network_id("testnet-10") == "testnet-10"
    assert normalize_node_network_id(" Kaspa:Testnet-10 ") == "testnet-10"
    assert normalize_node_network_id("kaspa:mainnet") == normalize_node_network_id("MAINNET") == "mainnet"
    for bad in (None, 2, "", "kaspa:", b"mainnet"):
        assert normalize_node_network_id(bad) is None


@pytest.mark.parametrize(
    ("gateway", "node"),
    [
        ("kaspa:mainnet", "testnet-10"),
        ("kaspa:testnet-10", "mainnet"),
        ("kaspa:testnet-10", "testnet-11"),
        ("kaspa:testnet-10", None),
    ],
)
async def test_connect_hard_fails_on_network_mismatch(gateway: str, node: object) -> None:
    client = NodeClient(network_id=node)
    engine = _engine(client, gateway)
    with pytest.raises(NodeNetworkMismatchError) as exc:
        await engine._connect_once()
    assert isinstance(exc.value, RpcUnavailableError) and exc.value.code == "rpc_unavailable"
    assert "KASPA_NETWORK" in exc.value.message
    # Refused immediately (no retry into the wrong node), disconnected, never kept as the engine's client.
    assert (client.connect_calls, client.info_calls, client.disconnect_calls) == (1, 1, 1)
    assert not engine.is_connected()
    assert engine.node_network_ok is False
    assert engine.node_synced is None and engine.node_utxo_index is None and engine.node_virtual_daa_score is None


@pytest.mark.parametrize(("gateway", "node"), [("kaspa:testnet-10", "testnet-10"), ("kaspa:mainnet", "mainnet")])
async def test_connect_succeeds_on_match_and_tracks_sync(gateway: str, node: str) -> None:
    client = NodeClient(network_id=node, synced=False, daa=42)
    engine = _engine(client, gateway)
    # An unsynced node stays connected (so /healthz can show it) but is gated for payments.
    assert await engine._connect_once() is client
    assert engine.is_connected() and client.disconnect_calls == 0
    assert engine.node_status() == {
        "node_network_ok": True,
        "node_synced": False,
        "node_utxo_index": True,
        "virtual_daa_score": 42,
    }
    client.synced, client.daa = True, 43
    await engine.refresh_node_status()
    assert engine.node_status() == {
        "node_network_ok": True,
        "node_synced": True,
        "node_utxo_index": True,
        "virtual_daa_score": 43,
    }
    client.synced, client.daa = "yes", True  # malformed values are never trusted
    await engine.refresh_node_status()
    assert (engine.node_synced, engine.node_virtual_daa_score) == (False, None)
    await engine.stop()


@pytest.mark.parametrize("synced", BAD_BOOLS, ids=BAD_BOOL_IDS)
async def test_m1_unsynced_node_stays_connected_but_is_gated(synced: object) -> None:
    client = NodeClient(synced=synced)
    engine = _engine(client)
    assert await engine._connect_once() is client  # connection kept for /healthz
    assert engine.is_connected() and client.disconnect_calls == 0
    assert (engine.node_network_ok, engine.node_synced, engine.node_utxo_index) == (True, False, True)
    # Every payment / UTXO / chain entry point fails closed with rpc_unavailable.
    for call in (engine.block_dag_info, lambda: engine.utxos_for_address("kaspatest:x"), engine._sink_hash):
        with pytest.raises(NodeNotSyncedError) as exc:
            await call()
        assert isinstance(exc.value, RpcUnavailableError) and exc.value.code == "rpc_unavailable"
    with pytest.raises(NodeNotSyncedError):
        await engine._ready_client()
    # Once the node reports isSynced=True the very next call works (fast path re-checks the unverified handshake).
    client.synced = True
    assert (await engine.block_dag_info())["virtualDaaScore"] == 1
    assert engine.node_synced is True
    await engine.stop()


@pytest.mark.parametrize("utxo_index", BAD_BOOLS, ids=BAD_BOOL_IDS)
async def test_m2_missing_utxo_index_is_refused(utxo_index: object) -> None:
    client = NodeClient(utxo_index=utxo_index)
    engine = _engine(client)
    with pytest.raises(NodeNoUtxoIndexError) as exc:
        await engine._connect_once()
    assert isinstance(exc.value, RpcUnavailableError) and exc.value.code == "rpc_unavailable"
    assert (client.connect_calls, client.info_calls, client.disconnect_calls) == (1, 1, 1)
    assert not engine.is_connected()
    assert (engine.node_network_ok, engine.node_utxo_index) == (True, False)  # diagnostic survives the disconnect
    assert engine.node_status()["node_utxo_index"] is False


async def test_refresh_drops_a_node_that_lost_its_utxo_index() -> None:
    client = NodeClient()
    engine = _engine(client)
    await engine._connect_once()
    client.utxo_index = False
    await engine.refresh_node_status()
    assert not engine.is_connected() and engine.node_utxo_index is False
    assert client.disconnect_calls == 1


async def test_refresh_drops_a_node_that_switched_network() -> None:
    client = NodeClient()
    engine = _engine(client)
    await engine._connect_once()
    client.network_id = "mainnet"
    await engine.refresh_node_status()
    assert not engine.is_connected() and engine.node_network_ok is False
    assert client.disconnect_calls == 1


async def test_server_info_failure_refuses_the_connection_after_retries() -> None:
    client = NodeClient(info_error=RuntimeError("boom"))
    engine = _engine(client)
    with pytest.raises(RpcUnavailableError, match="get_server_info failed"):
        await engine._connect_once()
    assert client.info_calls == 3 and client.disconnect_calls == 3
    assert not engine.is_connected()


async def test_poll_failure_keeps_connection_but_never_reports_synced() -> None:
    client = NodeClient()
    engine = _engine(client)
    await engine._connect_once()
    client.info_error = RuntimeError("transient")
    await engine.refresh_node_status()
    assert engine.is_connected() and engine.node_synced is None and engine.node_network_ok is True
    # Fail closed while the sync state is unknown; recovers on the next successful handshake.
    with pytest.raises(RpcUnavailableError):
        await engine.block_dag_info()
    assert engine.is_connected()
    client.info_error = None
    assert (await engine.block_dag_info())["virtualDaaScore"] == 1
    assert engine.node_synced is True


async def test_l3_cached_client_without_verified_handshake_is_rechecked() -> None:
    client = NodeClient()
    engine = _engine(client)
    await engine._connect_once()
    assert client.info_calls == 1
    assert await engine._connect_once() is client  # fully verified: fast path, no extra RPC
    assert client.info_calls == 1
    engine.node_synced = None  # e.g. a failed poll
    assert await engine._connect_once() is client
    assert client.info_calls == 2 and engine.node_synced is True
    engine.node_utxo_index = None
    client.network_id = "mainnet"  # the cached node changed network: refused and dropped on the fast path
    with pytest.raises(NodeNetworkMismatchError):
        await engine._connect_once()
    assert not engine.is_connected() and client.disconnect_calls == 1


@pytest.mark.parametrize("score", [-1, True, 2**63, 1.5, "7", None])
async def test_virtual_daa_score_is_bounded(score: object) -> None:
    engine = _engine(NodeClient(daa=score))
    await engine._connect_once()
    assert engine.node_virtual_daa_score is None
    for good in (0, 2**63 - 1):
        engine._apply_server_info(
            {"networkId": "testnet-10", "isSynced": True, "hasUtxoIndex": True, "virtualDaaScore": good}
        )
        assert engine.node_virtual_daa_score == good


def test_check_sync_script_bounds_the_daa_score() -> None:
    path = Path(__file__).resolve().parents[3] / "infra" / "node" / "check-sync.py"
    spec = importlib.util.spec_from_file_location("check_sync", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert [module._score(v) for v in (0, 5, 2**63 - 1)] == [0, 5, 2**63 - 1]
    assert [module._score(v) for v in (-1, True, 2**63, 1.5, None, "1")] == [None] * 6


async def test_supervisor_polls_node_status(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import kaspa_engine as module

    monkeypatch.setattr(module, "HEALTH_POLL_SECONDS", 0.01)
    client = NodeClient(synced=False)
    engine = _engine(client)
    await engine.start()
    assert engine.is_connected() and engine.node_synced is False
    client.synced = True
    for _ in range(100):
        if engine.node_synced:
            break
        await asyncio.sleep(0.01)
    await engine.stop()
    assert engine.node_synced is True and client.info_calls >= 2


async def test_client_without_server_info_is_unknown() -> None:
    @dataclass
    class Legacy:
        connected: bool = False

        @property
        def is_connected(self) -> bool:
            return self.connected

        async def connect(self, **_: Any) -> None:
            self.connected = True

        async def disconnect(self) -> None:
            self.connected = False

    engine = _engine(Legacy())  # type: ignore[arg-type]
    await engine._connect_once()
    assert engine.node_status() == {
        "node_network_ok": None,
        "node_synced": None,
        "node_utxo_index": None,
        "virtual_daa_score": None,
    }
    assert await engine._ready_client() is not None  # clients without get_server_info are never gated


# ---------------------------------------------------------------- channel voucher network (L2)


def _channel_case(network: ChannelNetwork, secret: bytes = BUYER_SECRET) -> tuple[ChannelSnapshot, VoucherIn]:
    price = 100_000_000
    digest = voucher_digest(network, COV_ID, 1, price)
    snapshot = ChannelSnapshot(
        covenant_id=COV_ID.hex(),
        buyer_pubkey=BUYER.hex(),
        capacity_sompi=10_000_000_000,
        open_daa=0,
        timeout_daa=864_000,
        last_sequence=0,
        last_settled_sompi=0,
        status="open",
    )
    voucher = VoucherIn(
        covenant_id=COV_ID.hex(), sequence=1, settled_sompi=price, sig=sign_schnorr(digest, secret, bytes(32)).hex()
    )
    return snapshot, voucher


def test_check_voucher_network_parameter() -> None:
    price = 100_000_000
    tn_channel, tn_voucher = _channel_case(ChannelNetwork.TESTNET_10)
    main_channel, main_voucher = _channel_case(ChannelNetwork.MAINNET)
    # Default stays testnet-10 (backwards compatible).
    assert check_voucher(tn_channel, tn_voucher, price, 0).sequence == 1
    assert check_voucher(tn_channel, tn_voucher, price, 0, ChannelNetwork.TESTNET_10).sequence == 1
    assert check_voucher(main_channel, main_voucher, price, 0, 0x01).sequence == 1
    for channel, voucher, network in (
        (tn_channel, tn_voucher, 0x01),  # a TN10 signature never verifies as a mainnet voucher
        (main_channel, main_voucher, 0x02),  # and a mainnet signature never verifies on TN10
        (main_channel, main_voucher, ChannelNetwork.TESTNET_10),
    ):
        with pytest.raises(VoucherRejected) as exc:
            check_voucher(channel, voucher, price, 0, network)
        assert exc.value.code == "bad_signature"
    with pytest.raises(VoucherRejected) as default_exc:
        check_voucher(main_channel, main_voucher, price, 0)
    assert default_exc.value.code == "bad_signature"
    with pytest.raises(ValueError, match="is not a valid ChannelNetwork"):
        check_voucher(tn_channel, tn_voucher, price, 0, 3)
