"""Wave 4A PR-4A-1: mainnet_strict startup validator, DB/Redis chain markers and env-configurable platform fees."""

import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from kaspa import PrivateKey
from pydantic import SecretStr, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import pay_orders, schemas
from app.chain_guard import (
    REDIS_NETWORK_MARKER_KEY,
    ChainGuardUnavailableError,
    ChainMismatchError,
    network_slug,
    redis_key_prefix,
    scoped_redis_key,
    verify_chain_markers,
)
from app.config import PLATFORM_FEE_BPS, PLATFORM_FEE_MIN_SOMPI, Settings, get_settings, mainnet_strict_problems
from tests.conftest import TREASURY

MAINNET_TREASURY = PrivateKey("07" * 32).to_address("mainnet").to_string()
MAINNET_OTHER = PrivateKey("09" * 32).to_address("mainnet").to_string()
REPO_ROOT = Path(__file__).resolve().parents[3]


def mainnet(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "kaspa_network": "kaspa:mainnet",
        "kasgate_treasury_address": MAINNET_TREASURY,
        "public_base_url": "https://api.kasgate.example",
        "database_url": "postgresql+asyncpg://kasgate:Zq7v-9xKp2LmW4rT@postgres:5432/kasgate",
        "redis_url": "redis://:Hd8s-Q2nV7cYp0eX@redis:6379/0",
        "kaspa_rpc_url": "ws://kaspad:17110",
        "encryption_key": Fernet.generate_key().decode(),
    }
    values.update(overrides)
    return Settings(**values)


def strict_error(**overrides: Any) -> str:
    with pytest.raises(ValidationError) as caught:
        mainnet(**overrides)
    return str(caught.value)


# ---------------------------------------------------------------- mainnet_strict


def test_valid_mainnet_config_passes() -> None:
    settings = mainnet(gateway_public_ips=["203.0.113.7"], cors_origins=["https://kasgate.example"])
    assert settings.kaspa_network == "kaspa:mainnet"
    assert mainnet_strict_problems(settings) == []


def test_testnet_settings_are_untouched_by_mainnet_strict() -> None:
    settings = Settings()
    assert settings.kaspa_network == "kaspa:testnet-10"
    assert settings.kasgate_treasury_address == TREASURY
    # The same leftovers that fail mainnet are fine on testnet-10 (validator only runs on kaspa:mainnet).
    Settings(
        kaspa_rpc_url="ws://electron-10.kaspa.stream:17210",
        database_url="postgresql+asyncpg://kasgate:change-me-postgres-password@postgres:5432/kasgate",
        redis_url="redis://:change-me-redis-password@redis:6379/0",
        faucet_private_key="11" * 32,
        channels_enabled=True,
    )


def test_kaspatest_treasury_fails_on_mainnet() -> None:
    message = strict_error(kasgate_treasury_address=TREASURY)
    assert "KASGATE_TREASURY_ADDRESS" in message


@pytest.mark.parametrize(
    "overrides",
    [
        {"cors_origins": [f"https://shop.example/{TREASURY}"]},
        {"gateway_public_hostnames": [TREASURY.upper()]},
        {"kasgate_public_origin": f"https://x.example/?to={TREASURY}"},
    ],
)
def test_any_kaspatest_address_in_settings_fails_on_mainnet(overrides: dict[str, Any]) -> None:
    message = strict_error(**overrides)
    assert "mainnet_strict" in message and "kaspatest:" in message
    assert list(overrides)[0].upper() in message


def test_mainnet_strict_scans_every_field_for_kaspatest() -> None:
    settings = mainnet().model_copy(update={"kasgate_treasury_address": TREASURY, "upstream_admin_merchant_ids": []})
    assert any("KASGATE_TREASURY_ADDRESS" in problem for problem in mainnet_strict_problems(settings))


@pytest.mark.parametrize(
    "overrides",
    [
        {"database_url": "postgresql+asyncpg://kasgate:change-me-postgres-password@postgres:5432/kasgate"},
        {"redis_url": "redis://:change-me-redis-password@redis:6379/0"},
        {"database_url": "postgresql+asyncpg://kasgate:CHANGE_ME@postgres:5432/kasgate"},
        {"redis_url": "redis://:changeme@redis:6379/0"},
        {"database_url": "postgresql+asyncpg://postgres:postgres@postgres:5432/kasgate"},
        {"database_url": "postgresql+asyncpg://kasgate:password@postgres:5432/kasgate"},
        {"redis_url": "redis://:redis@redis:6379/0"},
        {"redis_url": "redis://default:@redis:6379/0"},
    ],
)
def test_placeholder_passwords_fail_on_mainnet(overrides: dict[str, Any]) -> None:
    message = strict_error(**overrides)
    assert f"{list(overrides)[0].upper()} uses a placeholder or default password" in message


def test_invalid_fernet_key_fails_on_mainnet() -> None:
    message = strict_error(encryption_key="A" * 44)  # right length, not 32 url-safe base64 bytes
    assert "ENCRYPTION_KEY is not a valid Fernet key" in message
    assert "not a valid Fernet key" in strict_error(encryption_key="!" * 44)


@pytest.mark.parametrize(
    "rpc_url",
    [
        "ws://kaspad:17210",
        "ws://node.example:16210",
        "wss://electron-10.kaspa.stream",
        "wss://TESTNET-10.node.example/borsh",
        "ws://my-Testnet-node:17110",
    ],
)
def test_tn10_rpc_url_fails_on_mainnet(rpc_url: str) -> None:
    assert "KASPA_RPC_URL points at a testnet-10 node" in strict_error(kaspa_rpc_url=rpc_url)


def test_mainnet_rpc_and_resolver_pass() -> None:
    for url in ("ws://kaspad:17110", "wss://mainnet.node.example:443", None):
        assert mainnet(kaspa_rpc_url=url).kaspa_rpc_url == url


def test_faucet_and_channels_flags_fail_on_mainnet() -> None:
    assert "faucet" in strict_error(faucet_private_key="11" * 32).lower()
    assert "CHANNELS_ENABLED" in strict_error(channels_enabled=True)


def test_mainnet_strict_flags_every_testnet_only_flag_or_key() -> None:
    clean = mainnet()
    keyed = clean.model_copy(update={"faucet_private_key": SecretStr("11" * 32)})
    assert any("FAUCET_PRIVATE_KEY" in problem for problem in mainnet_strict_problems(keyed))
    # Any future bool flag named *demo* / *sandbox* / *mock* is covered by the same scan.
    problems = mainnet_strict_problems(clean.model_copy(update={"channels_enabled": True}))
    assert problems == ["CHANNELS_ENABLED is testnet-10 only"]
    # Faucet amounts and caps are inert without the key.
    assert mainnet_strict_problems(clean.model_copy(update={"faucet_amount_sompi": 1})) == []


def test_mainnet_strict_reports_all_problems_at_once() -> None:
    settings = mainnet().model_copy(
        update={
            "redis_url": "redis://:change-me-redis-password@redis:6379/0",
            "kaspa_rpc_url": "ws://kaspad:17210",
            "encryption_key": "A" * 44,
        }
    )
    problems = mainnet_strict_problems(settings)
    assert len(problems) == 3


# ---------------------------------------------------------------- platform fee settings


def test_platform_fee_defaults_match_contract() -> None:
    settings = Settings()
    assert settings.platform_fee_bps == PLATFORM_FEE_BPS == 150
    assert settings.platform_fee_min_sompi == PLATFORM_FEE_MIN_SOMPI == 20_000_000
    # Default splits are exactly the CONTRACT v2.1 numbers.
    assert schemas.compute_fee_split(2_000_000_000).fee_sompi == 30_000_000
    assert schemas.compute_fee_split(100_000_000).fee_sompi == 20_000_000
    assert schemas.min_price_sompi() == 60_000_000
    # An explicit floor keeps the exact CONTRACT v2.1 math the buyer SDKs mirror.
    assert schemas.compute_fee_split(100_000_000, 1).fee_sompi == 1_500_000
    assert schemas.min_price_sompi(1) == 3
    assert pay_orders.platform_fee_sompi(100 * 100_000_000) == 150_000_000
    assert pay_orders.platform_fee_sompi(5 * 100_000_000) == 20_000_000


def test_platform_fee_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLATFORM_FEE_BPS", "250")
    monkeypatch.setenv("PLATFORM_FEE_MIN_SOMPI", "30000000")
    settings = Settings()
    assert (settings.platform_fee_bps, settings.platform_fee_min_sompi) == (250, 30_000_000)


@pytest.mark.parametrize("bps", [-1, 1001, 5000])
def test_platform_fee_bps_bounds(bps: int) -> None:
    with pytest.raises(ValidationError):
        Settings(platform_fee_bps=bps)


def test_platform_fee_bps_below_verifier_floor_refused() -> None:
    with pytest.raises(ValidationError, match="not supported yet"):
        Settings(platform_fee_bps=149)
    with pytest.raises(ValidationError, match="not supported yet"):
        Settings(platform_fee_bps=0)
    assert Settings(platform_fee_bps=1000).platform_fee_bps == 1000


def test_platform_fee_min_sompi_bounds() -> None:
    with pytest.raises(ValidationError):
        Settings(platform_fee_min_sompi=-1)
    assert Settings(platform_fee_min_sompi=0).platform_fee_min_sompi == 0


def test_platform_fee_overrides_flow_through(monkeypatch: pytest.MonkeyPatch) -> None:
    custom = get_settings().model_copy(update={"platform_fee_bps": 300, "platform_fee_min_sompi": 50_000_000})
    monkeypatch.setattr(schemas, "get_settings", lambda: custom)
    monkeypatch.setattr(pay_orders, "get_settings", lambda: custom)
    # 402 proxy split: 3% of 20 KAS = 0.6 KAS; floor raised to 0.5 KAS for small totals.
    assert schemas.compute_fee_split(2_000_000_000).fee_sompi == 60_000_000
    assert schemas.compute_fee_split(200_000_000).fee_sompi == 50_000_000
    assert schemas.min_price_sompi() == 50_000_000 + 2 * 20_000_000
    # An explicitly passed floor is never raised (contract/SDK parity).
    assert schemas.compute_fee_split(200_000_000, 1).fee_sompi == 6_000_000
    assert schemas.min_price_sompi(1) == 3
    # Pay: same rate and floor, still capped at the gross.
    assert pay_orders.platform_fee_sompi(100 * 100_000_000) == 300_000_000
    assert pay_orders.platform_fee_sompi(5 * 100_000_000) == 50_000_000
    assert pay_orders.platform_fee_sompi(10_000_000) == 10_000_000
    # A fee floor below the KIP-9 output floor never lowers the 402 treasury output.
    low = custom.model_copy(update={"platform_fee_bps": 150, "platform_fee_min_sompi": 1})
    monkeypatch.setattr(schemas, "get_settings", lambda: low)
    assert schemas.compute_fee_split(100_000_000).fee_sompi == 20_000_000


async def test_directory_manifest_reports_configured_fee_bps(client: Any) -> None:
    response = await client.get("/v1/directory")
    assert response.status_code == 200
    assert response.json()["platform_fee_bps"] == 150


# ---------------------------------------------------------------- chain markers


@pytest_asyncio.fixture(loop_scope="session")
async def chain_db(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with sessionmaker() as session:
        await session.execute(text("DELETE FROM chain_meta"))
        await session.commit()
    yield sessionmaker
    async with sessionmaker() as session:
        await session.execute(text("DELETE FROM chain_meta"))
        await session.commit()


async def _stored_network(maker: async_sessionmaker[AsyncSession]) -> str | None:
    async with maker() as session:
        value = (await session.execute(text("SELECT network FROM chain_meta WHERE id = 1"))).scalar_one_or_none()
    return None if value is None else str(value)


async def test_first_boot_writes_markers_and_repeat_boot_passes(
    chain_db: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    settings = get_settings()
    assert await _stored_network(chain_db) is None
    assert await redis.get(REDIS_NETWORK_MARKER_KEY) is None
    await verify_chain_markers(chain_db, redis, settings)
    assert await _stored_network(chain_db) == "kaspa:testnet-10"
    assert await redis.get(REDIS_NETWORK_MARKER_KEY) == "kaspa:testnet-10"
    await verify_chain_markers(chain_db, redis, settings)  # second boot, same network
    await verify_chain_markers(chain_db, redis, settings)
    async with chain_db() as session:
        assert (await session.execute(text("SELECT count(*) FROM chain_meta"))).scalar_one() == 1


async def test_db_marker_mismatch_fails_closed(chain_db: async_sessionmaker[AsyncSession], redis: Any) -> None:
    await verify_chain_markers(chain_db, redis, get_settings())
    await redis.delete(REDIS_NETWORK_MARKER_KEY)  # isolate the DB check
    other = get_settings().model_copy(update={"kaspa_network": "kaspa:mainnet"})
    with pytest.raises(ChainMismatchError, match="this database belongs to kaspa:testnet-10"):
        await verify_chain_markers(chain_db, redis, other)
    assert await _stored_network(chain_db) == "kaspa:testnet-10"  # never overwritten


async def test_redis_marker_mismatch_fails_closed(chain_db: async_sessionmaker[AsyncSession], redis: Any) -> None:
    await redis.set(REDIS_NETWORK_MARKER_KEY, "kaspa:mainnet")
    with pytest.raises(ChainMismatchError, match="this Redis belongs to kaspa:mainnet"):
        await verify_chain_markers(chain_db, redis, get_settings())
    assert await redis.get(REDIS_NETWORK_MARKER_KEY) == "kaspa:mainnet"  # SET NX never overwrites


async def test_redis_marker_bytes_values_are_compared(chain_db: async_sessionmaker[AsyncSession]) -> None:
    import fakeredis

    raw = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=False)
    try:
        await verify_chain_markers(chain_db, raw, get_settings())
        await verify_chain_markers(chain_db, raw, get_settings())
        assert await raw.get(REDIS_NETWORK_MARKER_KEY) == b"kaspa:testnet-10"
    finally:
        await raw.aclose()


class _DownRedis:
    async def set(self, name: str, value: str, *, nx: bool = False) -> Any:
        raise ConnectionError("redis down")

    async def get(self, name: str) -> Any:
        raise ConnectionError("redis down")


async def test_unreachable_markers_fail_closed_on_mainnet_only(
    chain_db: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    dead_engine = create_async_engine("postgresql+asyncpg://postgres@/unused?host=/nonexistent", poolclass=NullPool)
    dead = async_sessionmaker(dead_engine, expire_on_commit=False)
    try:
        testnet = get_settings()
        await verify_chain_markers(dead, _DownRedis(), testnet)  # testnet-10: logged, starts as before
        main_settings = testnet.model_copy(update={"kaspa_network": "kaspa:mainnet"})
        with pytest.raises(ChainGuardUnavailableError, match="database"):
            await verify_chain_markers(dead, redis, main_settings)
        with pytest.raises(ChainGuardUnavailableError, match="Redis"):
            await verify_chain_markers(chain_db, _DownRedis(), main_settings)
    finally:
        await dead_engine.dispose()


def test_network_scoped_redis_keys_never_collide() -> None:
    assert network_slug("kaspa:testnet-10") == "tn10"
    assert network_slug("kaspa:mainnet") == "mainnet"
    assert network_slug("kaspa:Testnet-11") == "testnet-11"
    assert redis_key_prefix("kaspa:testnet-10") == "kasgate:tn10:"
    assert redis_key_prefix("kaspa:mainnet") == "kasgate:mainnet:"
    assert redis_key_prefix("kaspa:testnet-10") != redis_key_prefix("kaspa:mainnet")
    tn10 = scoped_redis_key("kaspa:testnet-10", "pay", "session", "pay_1")
    main = scoped_redis_key("kaspa:mainnet", "pay", "session", "pay_1")
    assert tn10 == "kasgate:tn10:pay:session:pay_1"
    assert main == "kasgate:mainnet:pay:session:pay_1"
    assert tn10 != main
    with pytest.raises(ValueError):
        scoped_redis_key("kaspa:mainnet")
    with pytest.raises(ValueError):
        scoped_redis_key("kaspa:mainnet", "")
    with pytest.raises(ValueError):
        network_slug("kaspa:")


def test_lifespan_runs_the_chain_guard() -> None:
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text()
    assert "await verify_chain_markers(get_sessionmaker(), redis, settings)" in source


# ---------------------------------------------------------------- infra templates


def test_backup_script_parses_and_is_executable() -> None:
    script = REPO_ROOT / "infra" / "deploy" / "backup-postgres.sh"
    assert script.stat().st_mode & 0o111
    subprocess.run(["bash", "-n", str(script)], check=True)  # noqa: S603, S607


def test_mainnet_env_template_has_no_testnet_or_demo_keys() -> None:
    body = (REPO_ROOT / "infra" / ".env.mainnet.example").read_text()
    values = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in body.splitlines()
        if line and not line.startswith("#") and "=" in line
    }
    assert values["KASPA_NETWORK"] == "kaspa:mainnet"
    assert not any("kaspatest:" in value for value in values.values())
    assert not any(marker in key.upper() for key in values for marker in ("FAUCET", "DEMO", "SANDBOX"))
    assert not any("change-me" in value.lower() for value in values.values())
    for key in ("PLATFORM_FEE_BPS", "PLATFORM_FEE_MIN_SOMPI", "UPSTREAM_ADMIN_MERCHANT_IDS", "GATEWAY_PUBLIC_IPS"):
        assert key in values
