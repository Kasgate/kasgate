"""No-real-funds Mainnet Beta configuration dry run.

Loads a mainnet_strict-clean gateway configuration (KASPA_NETWORK=kaspa:mainnet, PLATFORM_FEE_BPS=75,
CHANNEL_BETA_MAX_CAPACITY_SOMPI=500000000000) and serves the gateway's public routes with it. Nothing here connects
to a Kaspa node, a swap provider or any chain: the database is the local test Postgres, Redis is fakeredis and the
node is the stub engine. No keys, no funds, no deploys.
"""

import base64
import hashlib
import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from kaspa import Address, PrivateKey
from pydantic import ValidationError

import app.api_routes as api_routes
import app.channel_gateway as channel_gateway
import app.fees_routes as fees_routes
import app.proxy as proxy
from app.channels import VerifiedOpen
from app.channels.covenant import MAINNET_NETWORK_BYTE, redeem_script, script_public_key_bytes
from app.channels.voucher import CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS
from app.config import Settings, get_settings
from app.fees import PAY_DIRECT_L1_MIN_SOMPI, pay_fee_sompi
from app.kaspa_types import serialized_script_public_key, validate_kaspa_address
from app.schemas import HEADER_PAYMENT_REQUIRED
from app.settlement_verifier._common import KASPA_MAINNET
from app.settlement_verifier._common import validate_kaspa_address as validate_settlement_kaspa_address
from tests.channel_open_support import signed
from tests.conftest import TREASURY, Seed
from tests.test_channel_gateway import BUYER, BUYER_SECRET, MERCHANT_PK, OPEN_DAA
from tests.test_channel_gateway import channels_on as channels_on

MAINNET_TREASURY = PrivateKey("0a" * 32).to_address("mainnet").to_string()
# Mainnet Beta treasury / fee wallet (public address only; version 1 ECDSA P2PK, 33-byte compressed key payload).
# It becomes KASGATE_TREASURY_ADDRESS (the fee / treasury address) only at cutover, on the project owner's go-ahead;
# the TN10 configuration keeps its own kaspatest: treasury unchanged.
MAINNET_FEE_ADDRESS = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr"
CAP = 500_000_000_000
V2 = {"X-KasGate-Fee-Version": "2"}


def mainnet_env(**overrides: str) -> dict[str, str]:
    env = {
        "KASPA_NETWORK": "kaspa:mainnet",
        "PLATFORM_FEE_BPS": "75",
        "CHANNEL_BETA_MAX_CAPACITY_SOMPI": "500000000000",
        "KASGATE_TREASURY_ADDRESS": MAINNET_TREASURY,
        "KASPA_RPC_URL": "wss://mainnet-wrpc.example.invalid/kaspa/mainnet/wrpc/borsh",
        "PUBLIC_BASE_URL": "https://gw.kasgate.app",
        "GATEWAY_PUBLIC_HOSTNAMES": '["gw.kasgate.app","kasgate.app"]',
        "GATEWAY_PUBLIC_IPS": '["203.0.113.7"]',
        "CORS_ORIGINS": '["https://kasgate.app","https://www.kasgate.app"]',
        "DATABASE_URL": "postgresql+asyncpg://kasgate:Zq7v-9xKp2LmW4rT@postgres:5432/kasgate_mainnet",
        "REDIS_URL": "redis://:Hd8s-Q2nV7cYp0eX@redis:6379/0",
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }
    env.update(overrides)
    return env


def load_mainnet(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> Settings:
    for key, value in mainnet_env(**overrides).items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def raw_required(response: httpx.Response) -> dict[str, Any]:
    header = response.headers[HEADER_PAYMENT_REQUIRED]
    return dict(json.loads(base64.b64decode(header + "=" * (-len(header) % 4))))


def kaspa_exact_entries(response: httpx.Response) -> list[dict[str, Any]]:
    return [e for e in response.json()["accepts"] if e.get("scheme") == "kaspa-exact-v1"]


# ---------------------------------------------------------------- configuration


def test_mainnet_beta_configuration_loads_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_mainnet(monkeypatch)
    assert settings.kaspa_network == "kaspa:mainnet"
    assert settings.platform_fee_bps == 75
    assert settings.channel_beta_max_capacity_sompi == CAP
    assert settings.channels_enabled is False  # channels stay off on mainnet at launch


def test_mainnet_configuration_with_kaspatest_treasury_refuses_to_load(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="must start with .kaspa:. on kaspa:mainnet"):
        load_mainnet(monkeypatch, KASGATE_TREASURY_ADDRESS=TREASURY)


def test_kaspatest_addresses_are_rejected_on_mainnet() -> None:
    assert validate_kaspa_address(MAINNET_TREASURY, "kaspa:mainnet") == MAINNET_TREASURY
    with pytest.raises(ValueError, match="'kaspa:' prefix"):
        validate_kaspa_address(TREASURY, "kaspa:mainnet")
    with pytest.raises(ValueError, match="'kaspa:' prefix"):
        validate_kaspa_address(PrivateKey("0b" * 32).to_address("testnet").to_string(), "kaspa:mainnet")


# ---------------------------------------------------------------- mainnet fee / treasury address (version 1 ECDSA)


def test_mainnet_fee_address_is_a_clean_version_1_ecdsa_mainnet_address() -> None:
    assert Address.validate(MAINNET_FEE_ADDRESS)
    assert str(Address(MAINNET_FEE_ADDRESS).version) == "PubKeyECDSA"
    assert MAINNET_FEE_ADDRESS.startswith("kaspa:qyp")
    # every gateway validator accepts it on mainnet ...
    assert validate_kaspa_address(MAINNET_FEE_ADDRESS, "kaspa:mainnet") == MAINNET_FEE_ADDRESS
    assert validate_settlement_kaspa_address(MAINNET_FEE_ADDRESS, KASPA_MAINNET) == MAINNET_FEE_ADDRESS
    # ... pays to an ECDSA P2PK script (OP_DATA_33 <compressed key> OP_CHECKSIGECDSA) ...
    spk = serialized_script_public_key(MAINNET_FEE_ADDRESS)
    assert re.fullmatch(r"000021(02|03)[0-9a-f]{64}ab", spk), spk
    assert script_public_key_bytes(MAINNET_FEE_ADDRESS).hex() == spk
    # ... and is refused on testnet-10
    with pytest.raises(ValueError, match="'kaspatest:' prefix"):
        validate_kaspa_address(MAINNET_FEE_ADDRESS, "kaspa:testnet-10")


def test_mainnet_configuration_loads_clean_with_the_mainnet_fee_address(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_mainnet(monkeypatch, KASGATE_TREASURY_ADDRESS=MAINNET_FEE_ADDRESS)
    assert settings.kasgate_treasury_address == MAINNET_FEE_ADDRESS
    assert settings.kaspa_network == "kaspa:mainnet"


def test_channel_covenant_compiles_with_the_mainnet_fee_address() -> None:
    buyer = bytes.fromhex(BUYER)
    merchant = bytes.fromhex(MERCHANT_PK)
    treasury_spk = script_public_key_bytes(MAINNET_FEE_ADDRESS)
    for bps in (CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS):
        script = redeem_script(buyer, merchant, MAINNET_FEE_ADDRESS, OPEN_DAA, MAINNET_NETWORK_BYTE, bps)
        assert treasury_spk in script


# ---------------------------------------------------------------- routes served with the mainnet configuration


@pytest.fixture
def mainnet_routes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Every route module reads the mainnet view of the running test settings (same DB, Redis and stub node)."""
    base = get_settings()
    view = base.model_copy(
        update={
            "kaspa_network": "kaspa:mainnet",
            "platform_fee_bps": 75,
            "channel_beta_max_capacity_sompi": CAP,
        }
    )
    for module in (api_routes, fees_routes, proxy, channel_gateway):
        monkeypatch.setattr(module, "get_settings", lambda: view)
    import app.fees as fees

    monkeypatch.setattr("app.config.get_settings", lambda: view)
    assert fees.current_fee_version() == 2
    yield view


async def test_mainnet_402_is_v2_only_100_bps(
    client: httpx.AsyncClient, seeded: Seed, mainnet_routes: Settings
) -> None:
    for headers in ({}, {"X-KasGate-Fee-Version": "1"}, V2):
        response = await client.get("/p/weather", headers=headers)
        assert response.status_code == 402, response.text
        raw = raw_required(response)
        assert raw["extra"] == {"feeVersion": 2, "feeBps": 100}, headers
        for entry in kaspa_exact_entries(response):
            assert entry["extra"] == {"feeVersion": 2, "feeBps": 100}
        assert "150" not in json.dumps(raw.get("extra"))


async def test_mainnet_fees_schedule(client: httpx.AsyncClient, mainnet_routes: Settings) -> None:
    data = (await client.get("/v1/fees")).json()
    assert data["network"] == "kaspa:mainnet"
    assert data["pay"]["fee_bps"] == 75
    assert data["pay"]["direct_l1_min_sompi"] == PAY_DIRECT_L1_MIN_SOMPI == 2_667_000_000
    assert data["gatekeeper_402"]["v2_fee_bps"] == 100
    assert data["gatekeeper_402"]["v1_fallback_fee_bps"] is None  # no 150 bps v1 fallback on mainnet
    # Pay: 0 % under 26.67 KAS (fee waived), exactly 0.75 % from 26.67 KAS.
    assert pay_fee_sompi(26 * 100_000_000, 75, 20_000_000) == 0  # under 26.67 KAS: waived
    assert pay_fee_sompi(10 * 100_000_000, 75, 20_000_000) == 0
    assert pay_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI, 75, 20_000_000) == 20_002_500
    assert pay_fee_sompi(100 * 100_000_000, 75, 20_000_000) == 75_000_000


async def test_mainnet_directory_reports_100_bps(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, mainnet_routes: Settings
) -> None:
    await redis.flushall()
    response = await client.get("/v1/directory")
    assert response.status_code == 200
    body = json.loads(response.content)
    assert body["network"] == "kaspa:mainnet"
    assert body["platform_fee_bps"] == 100


async def test_testnet_directory_serves_100_bps(client: httpx.AsyncClient, redis: Any) -> None:
    await redis.flushall()
    body = (await client.get("/v1/directory")).json()
    assert body["network"] == "kaspa:testnet-10"
    assert body["platform_fee_bps"] == 100


async def test_channel_capacity_cap_rejects_above_5000_kas(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Channels are testnet-10 only at launch; the cap is checked on the channel open path with the beta cap set."""

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    view = get_settings().model_copy(update={"channel_beta_max_capacity_sompi": CAP})
    monkeypatch.setattr(channel_gateway, "get_settings", lambda: view)

    def body(capacity: int, tag: str) -> dict[str, Any]:
        return signed(
            {
                "slug": "weather",
                "funding_txid": hashlib.sha256(tag.encode()).hexdigest(),
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": capacity,
            },
            BUYER_SECRET,
        )

    over = await client.post("/v1/channels", json=body(CAP + 1, "dry-run-over"))
    assert (over.status_code, over.json()["error"]) == (400, "channel_capacity_exceeds_beta_cap")
    at = await client.post("/v1/channels", json=body(CAP, "dry-run-at"))
    assert at.status_code == 201, at.text
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.headers["X-KasGate-Channel-Max-Capacity-Sompi"] == str(CAP)
    assert params.headers["X-KasGate-Channel-Close-Fee-Bps"] == "100"  # pinned covenant, see the cutover runbook


# ---------------------------------------------------------------- pinned public nodes + failover + quorum

PUBLIC_PRIMARY = "wss://luna.kaspa.blue/kaspa/mainnet/wrpc/borsh"
PUBLIC_FALLBACKS = ",".join(
    [
        "wss://isla.kaspa.red/kaspa/mainnet/wrpc/borsh",
        "wss://eric.kaspa.stream/kaspa/mainnet/wrpc/borsh",
        "wss://dina.kaspa.green/kaspa/mainnet/wrpc/borsh",
        "wss://eva.kaspa.green/kaspa/mainnet/wrpc/borsh",
    ]
)


def test_pinned_public_wss_nodes_with_fallbacks_load_on_mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY, KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS)
    assert settings.rpc_urls == [PUBLIC_PRIMARY, *PUBLIC_FALLBACKS.split(",")]
    assert len(settings.rpc_urls) == 5  # 1 primary + 4 fallbacks
    assert settings.rpc_quorum_active is True  # automatic on mainnet with >= 2 pinned nodes
    assert settings.kaspa_rpc_quorum_nodes == 2
    assert settings.channel_beta_max_capacity_sompi == CAP  # beta caps stay low


def test_single_pinned_public_node_loads_without_quorum(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY)
    assert settings.rpc_fallback_urls == [] and settings.rpc_quorum_active is False


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"KASPA_RPC_URL": "ws://luna.kaspa.blue/kaspa/mainnet/wrpc/borsh"}, "plaintext ws://"),
        ({"KASPA_RPC_URL": "ws://1.1.1.1:17110"}, "plaintext ws://"),
        ({"KASPA_RPC_FALLBACK_URLS": "ws://isla.kaspa.red/kaspa/mainnet/wrpc/borsh"}, "plaintext ws://"),
        ({"KASPA_RPC_FALLBACK_URLS": "wss://muon-10.kaspa.blue/kaspa/testnet-10/wrpc/borsh"}, "testnet/devnet"),
        ({"KASPA_RPC_URL": ""}, "KASPA_RPC_URL is empty"),
    ],
)
def test_unsafe_pinned_nodes_refuse_mainnet(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, **overrides)
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"KASPA_RPC_FALLBACK_URLS": PUBLIC_FALLBACKS + ",wss://emma.kaspa.stream/x"}, "at most 4"),
        ({"KASPA_RPC_FALLBACK_URLS": PUBLIC_PRIMARY}, "must all be different"),
        ({"KASPA_RPC_FALLBACK_URLS": "https://isla.kaspa.red/x"}, "not a ws:// or wss:// URL"),
        ({"KASPA_RPC_REQUIRE_QUORUM": "true", "KASPA_RPC_FALLBACK_URLS": ""}, "KASPA_RPC_REQUIRE_QUORUM needs"),
        (
            {
                "KASPA_RPC_REQUIRE_QUORUM": "true",
                "KASPA_RPC_QUORUM_NODES": "3",
                "KASPA_RPC_FALLBACK_URLS": "wss://a.b/c",
            },
            "KASPA_RPC_REQUIRE_QUORUM needs",
        ),
    ],
)
def test_bad_fallback_or_quorum_settings_refuse_to_load(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY, **overrides)
    assert message in str(exc.value)


def test_private_plaintext_node_still_allowed_on_mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    for url in ("ws://kaspad:17110", "ws://10.0.0.5:17110", "ws://kaspad.internal:17110"):
        assert load_mainnet(monkeypatch, KASPA_RPC_URL=url).kaspa_rpc_url == url


def test_fallbacks_need_a_primary_on_any_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_RPC_URL", "")
    monkeypatch.setenv("KASPA_RPC_FALLBACK_URLS", "wss://isla.kaspa.red/x")
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert "KASPA_RPC_FALLBACK_URLS requires KASPA_RPC_URL" in str(exc.value)


# ---------------------------------------------------------------- QA round 2: mainnet 2-node startup rule, URL checks


def test_mainnet_single_node_refuses_to_start_without_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_RPC_ALLOW_SINGLE_NODE", "false")
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY)
    assert "kaspa:mainnet needs at least KASPA_RPC_QUORUM_NODES=2 pinned node URLs" in str(exc.value)
    with pytest.raises(ValidationError):
        load_mainnet(monkeypatch, KASPA_RPC_URL="ws://kaspad:17110")


def test_mainnet_single_node_opt_out_loads_without_quorum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_RPC_ALLOW_SINGLE_NODE", "true")
    settings = load_mainnet(monkeypatch, KASPA_RPC_URL="ws://kaspad:17110")
    assert settings.rpc_quorum_active is False


def test_mainnet_opt_out_does_not_disable_quorum_when_enough_nodes_are_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_RPC_ALLOW_SINGLE_NODE", "true")
    settings = load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY, KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS)
    assert settings.rpc_quorum_active is True


def test_mainnet_quorum_of_three_needs_three_pinned_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KASPA_RPC_ALLOW_SINGLE_NODE", raising=False)
    with pytest.raises(ValidationError):
        load_mainnet(
            monkeypatch,
            KASPA_RPC_URL=PUBLIC_PRIMARY,
            KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS.split(",")[0],
            KASPA_RPC_QUORUM_NODES="3",
        )
    settings = load_mainnet(
        monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY, KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS, KASPA_RPC_QUORUM_NODES="3"
    )
    assert settings.rpc_quorum_active is True


@pytest.mark.parametrize(
    "duplicate",
    [
        "wss://luna.kaspa.blue:443/kaspa/mainnet/wrpc/borsh",
        "wss://luna.kaspa.blue/kaspa/mainnet/wrpc/borsh/",
        "wss://luna.kaspa.blue./kaspa/mainnet/wrpc/borsh",
        "WSS://LUNA.kaspa.blue/kaspa/mainnet/wrpc/borsh",
    ],
)
def test_duplicate_nodes_are_detected_after_normalization(monkeypatch: pytest.MonkeyPatch, duplicate: str) -> None:
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, KASPA_RPC_URL=PUBLIC_PRIMARY, KASPA_RPC_FALLBACK_URLS=duplicate)
    assert "must all be different" in str(exc.value)


@pytest.mark.parametrize("url", ["ws://134744072:17110", "ws://0x08080808:17110", "ws://010010010010:17110"])
def test_numeric_single_label_ip_encodings_are_public(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, KASPA_RPC_URL=url, KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS)
    assert "plaintext ws://" in str(exc.value)


@pytest.mark.parametrize("url", ["https://luna.kaspa.blue/x", "http://kaspad:17110", "luna.kaspa.blue"])
def test_primary_scheme_must_be_ws_or_wss(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    with pytest.raises(ValidationError) as exc:
        load_mainnet(monkeypatch, KASPA_RPC_URL=url, KASPA_RPC_FALLBACK_URLS=PUBLIC_FALLBACKS)
    assert "ws:// or wss:// URL" in str(exc.value) or "ws://" in str(exc.value)
