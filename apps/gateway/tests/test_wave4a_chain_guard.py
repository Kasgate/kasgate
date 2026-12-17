"""Wave 4A PR-4A-1: mainnet_strict startup validator, DB/Redis chain markers and env-configurable platform fees."""

import base64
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

from app import api_routes, pay_orders, schemas
from app import main as app_main
from app.chain_guard import (
    REDIS_NETWORK_MARKER_KEY,
    ChainGuardUnavailableError,
    ChainMismatchError,
    network_slug,
    redis_key_prefix,
    scoped_redis_key,
    verify_chain_markers,
    verify_db_chain_marker,
)
from app.config import PLATFORM_FEE_BPS, PLATFORM_FEE_MIN_SOMPI, Settings, get_settings, mainnet_strict_problems
from tests.conftest import TREASURY, Seed, seed_endpoint

MAINNET_TREASURY = PrivateKey("07" * 32).to_address("mainnet").to_string()
MAINNET_OTHER = PrivateKey("09" * 32).to_address("mainnet").to_string()
REPO_ROOT = Path(__file__).resolve().parents[3]


def mainnet(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "kaspa_network": "kaspa:mainnet",
        "kasgate_treasury_address": MAINNET_TREASURY,
        "public_base_url": "https://api.kasgate.example",
        "gateway_public_hostnames": ["api.kasgate.example"],
        "gateway_public_ips": ["203.0.113.7"],
        "cors_origins": ["https://kasgate.example"],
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
    settings = mainnet()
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
        {"database_url": "postgresql+asyncpg://kasgate:kasgate1@postgres:5432/kasgate"},
        {"database_url": "postgresql+asyncpg://kasgate:Admin@postgres:5432/kasgate"},
        {"database_url": "postgresql+asyncpg://kasgate@postgres:5432/kasgate?password=postgres"},
        {"redis_url": "redis://redis:6379/0?password=change-me"},
    ],
)
def test_placeholder_passwords_fail_on_mainnet(overrides: dict[str, Any]) -> None:
    message = strict_error(**overrides)
    assert f"{list(overrides)[0].upper()} uses a placeholder or default password" in message


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"redis_url": "redis://redis:6379/0"}, "no password"),
        ({"redis_url": "redis://default:@redis:6379/0"}, "no password"),
        ({"redis_url": "redis://redis:6379/0?password="}, "no password"),
        ({"database_url": "postgresql+asyncpg://kasgate@db/x"}, "no password"),
        ({"database_url": "postgresql+asyncpg://kasgate:Ab3-x9@db/x"}, "a password shorter than 8 characters"),
        ({"redis_url": "redis://:Ab3-x9@redis:6379/0"}, "a password shorter than 8 characters"),
        ({"database_url": "postgresql+asyncpg://kasgate@db/x?password=short"}, "a password shorter than 8 characters"),
    ],
)
def test_missing_or_weak_passwords_fail_on_mainnet(overrides: dict[str, Any], reason: str) -> None:
    assert f"{list(overrides)[0].upper()} uses {reason}" in strict_error(**overrides)


def test_strong_query_string_password_passes_on_mainnet() -> None:
    settings = mainnet(redis_url="redis://redis:6379/0?password=Hd8s-Q2nV7cYp0eX")
    assert mainnet_strict_problems(settings) == []


def test_invalid_fernet_key_fails_on_mainnet() -> None:
    message = strict_error(encryption_key="A" * 44)  # right length, not 32 url-safe base64 bytes
    assert "ENCRYPTION_KEY is not a valid Fernet key" in message
    assert "not a valid Fernet key" in strict_error(encryption_key="!" * 44)


@pytest.mark.parametrize("raw", [bytes(32), b"\xff" * 32, b"ab" * 16, bytes(range(7)) * 4 + bytes(4)])
def test_degenerate_fernet_key_fails_on_mainnet(raw: bytes) -> None:
    key = base64.urlsafe_b64encode(raw).decode()
    Fernet(key.encode())  # a structurally valid key, so only the entropy check can refuse it
    assert "degenerate low-entropy key" in strict_error(encryption_key=key)


@pytest.mark.parametrize(
    "rpc_url",
    [
        "ws://kaspad:17210",
        "ws://node.example:16210",
        "wss://electron-10.kaspa.stream",
        "wss://TESTNET-10.node.example/borsh",
        "ws://my-Testnet-node:17110",
        "ws://kaspad:16211",
        "ws://kaspad:17211",
        "ws://kaspad:17310",
        "ws://127.0.0.1:18210",
        "ws://kaspad:18211",
        "wss://tn10.example.com",
        "wss://tn11.node.example/borsh",
        "wss://devnet.node.example",
        "ws://simnet-node:17110",
    ],
)
def test_testnet_rpc_url_fails_on_mainnet(rpc_url: str) -> None:
    assert "KASPA_RPC_URL points at a testnet/devnet node" in strict_error(kaspa_rpc_url=rpc_url)


@pytest.mark.parametrize("rpc_url", [None, "", "   "])
def test_empty_rpc_url_fails_on_mainnet(rpc_url: str | None) -> None:
    assert "KASPA_RPC_URL is empty" in strict_error(kaspa_rpc_url=rpc_url)


def test_mainnet_rpc_passes() -> None:
    for url in ("ws://kaspad:17110", "wss://mainnet.node.example:443", "ws://kaspad:172100"):
        assert mainnet(kaspa_rpc_url=url).kaspa_rpc_url == url


@pytest.mark.parametrize(
    "origin", ["*", "http://localhost:3000", "https://localhost", "http://127.0.0.1:3000", "https://*.kasgate.example"]
)
def test_wildcard_or_local_cors_fails_on_mainnet(origin: str) -> None:
    assert "CORS_ORIGINS contains" in strict_error(cors_origins=["https://kasgate.example", origin])


def test_default_cors_origin_fails_on_mainnet() -> None:
    assert Settings().cors_origins == ["http://localhost:3000"]
    assert "CORS_ORIGINS contains" in strict_error(cors_origins=Settings().cors_origins)


@pytest.mark.parametrize(
    "overrides",
    [
        {"gateway_public_hostnames": ["api.example.com"]},
        {"gateway_public_hostnames": ["api.kasgate.example", "WWW.Example.org"]},
        {"gateway_public_hostnames": ["gw.example.invalid"]},
        {"gateway_public_hostnames": ["gw-kasgate.dagvault.io"]},
        {"gateway_public_hostnames": ["kasgate.dagvault.io", "api.kasgate.example"]},
        {"public_base_url": "https://api.example.com"},
        {"public_base_url": "https://gw-kasgate.dagvault.io"},
        {"kasgate_public_origin": "https://www.example.org"},
    ],
)
def test_placeholder_or_tn10_public_hosts_fail_on_mainnet(overrides: dict[str, Any]) -> None:
    message = strict_error(**overrides)
    assert list(overrides)[0].upper() in message
    assert "placeholder host" in message or "testnet-10 host" in message


def test_default_public_hostnames_fail_on_mainnet() -> None:
    assert Settings().gateway_public_hostnames == ["gw-kasgate.dagvault.io", "kasgate.dagvault.io"]
    assert "testnet-10 host" in strict_error(gateway_public_hostnames=Settings().gateway_public_hostnames)


def test_empty_public_ips_fail_on_mainnet() -> None:
    assert "GATEWAY_PUBLIC_IPS is empty" in strict_error(gateway_public_ips=[])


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
    assert PLATFORM_FEE_BPS == 150  # the legacy 402 v1 rate (CONTRACT v2.1 split math below)
    assert settings.platform_fee_bps == 75  # KasGate Pay default (fee schedule v2); TN10 launch tier sets 0
    assert settings.platform_fee_min_sompi == PLATFORM_FEE_MIN_SOMPI == 20_000_000
    # Default splits are exactly the CONTRACT v2.1 numbers.
    assert schemas.compute_fee_split(2_000_000_000).fee_sompi == 30_000_000
    assert schemas.compute_fee_split(100_000_000).fee_sompi == 20_000_000
    assert schemas.min_price_sompi() == 60_000_000
    # An explicit floor keeps the exact CONTRACT v2.1 math the buyer SDKs mirror.
    assert schemas.compute_fee_split(100_000_000, 1).fee_sompi == 1_500_000
    assert schemas.min_price_sompi(1) == 3
    assert pay_orders.platform_fee_sompi(100 * 100_000_000) == 75_000_000
    assert pay_orders.platform_fee_sompi(5 * 100_000_000) == 0  # below the 0.2 KAS minimum: waived


def test_platform_fee_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLATFORM_FEE_BPS", "250")
    monkeypatch.setenv("PLATFORM_FEE_MIN_SOMPI", "30000000")
    settings = Settings()
    assert (settings.platform_fee_bps, settings.platform_fee_min_sompi) == (250, 30_000_000)


@pytest.mark.parametrize("bps", [-1, 1001, 5000])
def test_platform_fee_bps_bounds(bps: int) -> None:
    with pytest.raises(ValidationError):
        Settings(platform_fee_bps=bps)


@pytest.mark.parametrize("bps", [0, 100, 149, 150, 1000])
def test_platform_fee_bps_zero_to_1000_is_accepted(bps: int) -> None:
    # The 402 path no longer reads PLATFORM_FEE_BPS, so there is no "below the contract floor" refusal any more.
    assert Settings(platform_fee_bps=bps).platform_fee_bps == bps


@pytest.mark.parametrize("value", [0, 19_999_999, 10_000_000_001, 10**30])
def test_platform_fee_min_sompi_out_of_bounds_refused(value: int) -> None:
    with pytest.raises(ValidationError, match="PLATFORM_FEE_MIN_SOMPI must be between"):
        Settings(platform_fee_min_sompi=value)
    with pytest.raises(ValidationError):
        Settings(platform_fee_min_sompi=-1)


def test_platform_fee_min_sompi_bounds_follow_min_output() -> None:
    assert Settings(platform_fee_min_sompi=20_000_000).platform_fee_min_sompi == 20_000_000
    assert Settings(platform_fee_min_sompi=10_000_000_000).platform_fee_min_sompi == 10_000_000_000
    # Lowering the KIP-9 output floor lowers the smallest allowed Pay fee floor with it.
    assert Settings(min_output_sompi=10_000_000, platform_fee_min_sompi=10_000_000).platform_fee_min_sompi == 10_000_000
    with pytest.raises(ValidationError, match="PLATFORM_FEE_MIN_SOMPI must be between"):
        Settings(min_output_sompi=30_000_000)  # default Pay floor (0.2 KAS) would sit below the output floor


def test_402_challenge_ignores_platform_fee_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """PLATFORM_FEE_* configure Pay only: the 402 split stays max(ceil(1.5%), min_output_sompi) (SDK contract)."""
    baseline = {total: schemas.compute_fee_split(total) for total in (100_000_000, 1_000_000_000, 2_000_000_000)}
    min_price = schemas.min_price_sompi()
    custom = get_settings().model_copy(update={"platform_fee_bps": 200, "platform_fee_min_sompi": 30_000_000})
    monkeypatch.setattr(schemas, "get_settings", lambda: custom)
    monkeypatch.setattr(pay_orders, "get_settings", lambda: custom)
    for total, split in baseline.items():
        assert schemas.compute_fee_split(total) == split  # 200 bps / 0.3 KAS never leak into the 402 challenge
    assert schemas.compute_fee_split(1_000_000_000).fee_sompi == 20_000_000  # ceil(1.5%) = 15M, below the 20M floor
    assert schemas.compute_fee_split(2_000_000_000).fee_sompi == 30_000_000  # still 1.5%, not 2% (40M)
    assert schemas.min_price_sompi() == min_price == 60_000_000
    # ... while Pay picks both up.
    assert pay_orders.platform_fee_sompi(2_000_000_000) == 40_000_000
    assert pay_orders.platform_fee_sompi(100_000_000) == 0  # 2 % = 2M < the 0.3 KAS minimum: waived
    assert pay_orders.platform_fee_sompi(10_000_000) == 0


@pytest.mark.parametrize(
    ("bps", "min_sompi"), [(200, 20_000_000), (150, 30_000_000), (1000, 50_000_000), (0, 20_000_000)]
)
def test_402_fee_split_matches_the_sdk_formula_for_any_pay_fee(
    monkeypatch: pytest.MonkeyPatch, bps: int, min_sompi: int
) -> None:
    custom = get_settings().model_copy(update={"platform_fee_bps": bps, "platform_fee_min_sompi": min_sompi})
    monkeypatch.setattr(schemas, "get_settings", lambda: custom)
    floor = custom.min_output_sompi
    for total in (60_000_000, 100_000_000, 1_000_000_000, 10_000_000_000):
        expected = max(-(-total * 150 // 10_000), floor)  # buyer-sdk challenge.py / js-client challenge.ts
        assert schemas.compute_fee_split(total).fee_sompi == expected


def test_lowering_min_output_keeps_the_main_402_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    low = get_settings().model_copy(update={"min_output_sompi": 10_000_000, "platform_fee_min_sompi": 20_000_000})
    monkeypatch.setattr(schemas, "get_settings", lambda: low)
    assert schemas.min_price_sompi() == 30_000_000  # 3 * MIN_OUTPUT_SOMPI, exactly as on main
    assert schemas.compute_fee_split(30_000_000).fee_sompi == 10_000_000  # fee floor = MIN_OUTPUT_SOMPI, not 0.2 KAS
    assert schemas.compute_fee_split(100_000_000).fee_sompi == 10_000_000
    assert schemas.compute_fee_split(2_000_000_000).fee_sompi == 30_000_000
    # KasGate Pay keeps its own (higher) floor.
    monkeypatch.setattr(pay_orders, "get_settings", lambda: low)
    assert pay_orders.platform_fee_sompi(100_000_000) == 0  # 0.75 % < 0.2 KAS: waived


def test_pay_fee_overrides_flow_through(monkeypatch: pytest.MonkeyPatch) -> None:
    custom = get_settings().model_copy(update={"platform_fee_bps": 300, "platform_fee_min_sompi": 50_000_000})
    monkeypatch.setattr(pay_orders, "get_settings", lambda: custom)
    assert pay_orders.platform_fee_sompi(100 * 100_000_000) == 300_000_000
    assert pay_orders.platform_fee_sompi(5 * 100_000_000) == 0  # 3 % = 15M < the 0.5 KAS minimum: waived
    assert pay_orders.platform_fee_sompi(10_000_000) == 0
    zero = custom.model_copy(update={"platform_fee_bps": 0})
    monkeypatch.setattr(pay_orders, "get_settings", lambda: zero)
    assert pay_orders.platform_fee_sompi(100 * 100_000_000) == 0  # 0 bps is the zero-fee launch tier: no floor


async def test_directory_manifest_keeps_the_contract_fee_bps(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = get_settings().model_copy(update={"platform_fee_bps": 200})
    monkeypatch.setattr(api_routes, "get_settings", lambda: custom)
    response = await client.get("/v1/directory")
    assert response.status_code == 200
    assert response.json()["platform_fee_bps"] == 150  # the 402 wire contract, whatever Pay charges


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


async def test_mainnet_cannot_claim_a_legacy_database_with_merchants(
    chain_db: async_sessionmaker[AsyncSession], redis: Any, seeded: Seed
) -> None:
    """M1: a populated pre-0022 (testnet-10) database with an empty chain_meta is never claimed as mainnet."""
    main_settings = get_settings().model_copy(update={"kaspa_network": "kaspa:mainnet"})
    assert await _stored_network(chain_db) is None
    with pytest.raises(ChainMismatchError, match="legacy testnet-10 database"):
        await verify_db_chain_marker(chain_db, main_settings)
    with pytest.raises(ChainMismatchError, match="legacy testnet-10 database"):
        await verify_chain_markers(chain_db, redis, main_settings)
    assert await _stored_network(chain_db) is None  # nothing was written
    assert await redis.get(REDIS_NETWORK_MARKER_KEY) is None  # and the DB failure never claims Redis
    # The live testnet-10 gateway still boots on that very database and claims it.
    await verify_chain_markers(chain_db, redis, get_settings())
    assert await _stored_network(chain_db) == "kaspa:testnet-10"
    assert seeded.slug == "weather"


async def test_mainnet_claims_a_fresh_database(chain_db: async_sessionmaker[AsyncSession]) -> None:
    main_settings = get_settings().model_copy(update={"kaspa_network": "kaspa:mainnet"})
    assert await verify_db_chain_marker(chain_db, main_settings) == "kaspa:mainnet"
    assert await verify_db_chain_marker(chain_db, main_settings) == "kaspa:mainnet"
    assert await _stored_network(chain_db) == "kaspa:mainnet"
    # Once claimed, data may exist (a live mainnet gateway) and later boots still pass.
    await seed_endpoint(chain_db)
    assert await verify_db_chain_marker(chain_db, main_settings) == "kaspa:mainnet"


class _BrokenDatabaseSession:
    """A session factory whose connection fails with an unwrapped, non-SQLAlchemy error (e.g. asyncpg catalog)."""

    def __call__(self) -> "_BrokenDatabaseSession":
        return self

    async def __aenter__(self) -> "_BrokenDatabaseSession":
        raise RuntimeError('database "kasgate" does not exist')  # stands in for asyncpg.InvalidCatalogNameError

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_unwrapped_database_errors_do_not_crash_testnet_startup(redis: Any) -> None:
    broken: Any = _BrokenDatabaseSession()
    testnet = get_settings()
    await verify_chain_markers(broken, redis, testnet)  # testnet-10: warned about, starts as before
    main_settings = testnet.model_copy(update={"kaspa_network": "kaspa:mainnet"})
    with pytest.raises(ChainGuardUnavailableError, match="database"):
        await verify_chain_markers(broken, redis, main_settings)  # mainnet: fail closed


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


class _LifespanStop(Exception):
    """Stops the real lifespan right after the chain guard (nothing after it is under test here)."""


class _ClosableRedis:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


def _patch_lifespan_to_the_guard(
    monkeypatch: pytest.MonkeyPatch, guard: Any, redis_client: Any, sessionmaker: Any
) -> list[tuple[Any, Any, Any]]:
    calls: list[tuple[Any, Any, Any]] = []

    async def recording_guard(session_factory: Any, redis_arg: Any, settings: Any) -> None:
        calls.append((session_factory, redis_arg, settings))
        await guard(session_factory, redis_arg, settings)

    async def schema_ok(_engine: Any) -> None:
        return None

    monkeypatch.setattr(app_main, "check_database_schema", schema_ok)
    monkeypatch.setattr(app_main, "verify_chain_markers", recording_guard)
    monkeypatch.setattr(app_main, "get_sessionmaker", lambda: sessionmaker)
    monkeypatch.setattr(app_main.Redis, "from_url", lambda *args, **kwargs: redis_client)
    return calls


async def test_lifespan_awaits_the_chain_guard_before_anything_else(
    monkeypatch: pytest.MonkeyPatch, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    redis_client = _ClosableRedis()

    async def guard(_session_factory: Any, _redis: Any, _settings: Any) -> None:
        raise _LifespanStop

    calls = _patch_lifespan_to_the_guard(monkeypatch, guard, redis_client, sessionmaker)
    application = app_main.create_app()
    with pytest.raises(_LifespanStop):
        async with application.router.lifespan_context(application):
            pytest.fail("the lifespan must not yield after the chain guard raised")
    assert len(calls) == 1
    assert calls[0][0] is sessionmaker and calls[0][1] is redis_client and calls[0][2] is get_settings()
    assert redis_client.closed  # the client opened for the guard is never leaked when startup is refused
    assert not hasattr(application.state, "engine")  # nothing after the guard ran


async def test_lifespan_propagates_a_chain_mismatch(
    monkeypatch: pytest.MonkeyPatch, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    redis_client = _ClosableRedis()

    async def guard(_session_factory: Any, _redis: Any, _settings: Any) -> None:
        raise ChainMismatchError("chain guard: this database belongs to kaspa:mainnet")

    _patch_lifespan_to_the_guard(monkeypatch, guard, redis_client, sessionmaker)
    application = app_main.create_app()
    with pytest.raises(ChainMismatchError, match="this database belongs to kaspa:mainnet"):
        async with application.router.lifespan_context(application):
            pytest.fail("the lifespan must not yield on a chain mismatch")
    assert redis_client.closed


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
    # The locked Mainnet Beta Pay schedule: 0.75% with the 0.2 KAS minimum fee output (0% under 26.67 KAS).
    assert (values["PLATFORM_FEE_BPS"], values["PLATFORM_FEE_MIN_SOMPI"]) == ("75", "20000000")


def test_mainnet_compose_never_inherits_the_testnet_netsuffix() -> None:
    body = (REPO_ROOT / "infra" / "deploy" / "docker-compose.mainnet.yml").read_text()
    kaspad = body.split("  kaspad:", 1)[1]
    assert "environment: !override" in kaspad  # replaces (not merges) the base environment that sets "10"
    assert not [line for line in body.splitlines() if line.strip().startswith("KASPAD_NETSUFFIX")]
    assert "KASPAD_TESTNET: ${KASPAD_TESTNET:-false}" in kaspad


def test_mainnet_env_template_documents_the_docker_bridge_proxy_ip() -> None:
    env = (REPO_ROOT / "infra" / ".env.mainnet.example").read_text()
    nginx = (REPO_ROOT / "infra" / "deploy" / "nginx-mainnet.conf.example").read_text()
    assert "FORWARDED_ALLOW_IPS=172.17.0.1" in env and 'TRUSTED_PROXY_IPS=["172.17.0.1"]' in env
    assert "DOCKER BRIDGE" in env and "Docker bridge IP" in nginx
    assert "dedicated" in env and "TN10 gateway MUST boot first" in env.replace("testnet-10", "TN10")
