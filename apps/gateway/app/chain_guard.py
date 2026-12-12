"""Chain markers (Wave 4A): a gateway may only ever run against the database and Redis of its own Kaspa network.

On every boot `verify_chain_markers` claims, then asserts, two markers:

* PostgreSQL: the single `chain_meta` row (`id = 1`, Alembic 0022_chain_meta). The first boot inserts
  `(1, KASPA_NETWORK)` with `ON CONFLICT (id) DO NOTHING`; every boot then reads it back.
* Redis: `kasgate:meta:network`, claimed atomically with `SET ... NX` and read back.

A stored network that differs from `KASPA_NETWORK` raises `ChainMismatchError` and the gateway refuses to start, so
a mainnet gateway can never point at a testnet-10 database or Redis (or the reverse). When a marker cannot be checked
at all (database or Redis unreachable, table missing), kaspa:mainnet fails closed with `ChainGuardUnavailableError`
while testnet-10 only logs it and starts as before (/healthz still reports the outage).

Legacy databases: a database that already holds testnet-10 data must never be claimed as mainnet. Migration 0022 seeds
such a database (merchants / endpoints / pay_orders rows) as `kaspa:testnet-10`, and a `kaspa:mainnet` gateway refuses
the first claim of a database that already has any of those rows (ChainMismatchError).

Redis: mainnet MUST use its own dedicated Redis instance. `kasgate:meta:network` is deliberately one shared key (not
network-scoped) so that a mainnet and a testnet-10 gateway pointed at the same Redis collide and detect the mismatch.
A legacy/shared Redis has no marker yet, so the testnet-10 gateway must boot first to write `kaspa:testnet-10`
(`SET NX`) before any mainnet gateway is ever started against it; otherwise mainnet would claim it.

`redis_key_prefix` / `scoped_redis_key` build network-scoped Redis keys (`kasgate:tn10:...`,
`kasgate:mainnet:...`). They are reserved for the Wave 4B key migration: existing testnet-10 keys keep their current
unprefixed names (renaming them would orphan live sessions, rate limits and locks), so nothing calls them yet except
tests. New mainnet-only keys should be built with them.
"""

import logging
import re
from typing import Any, Final

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings

logger = logging.getLogger("kasgate.chain_guard")

REDIS_NETWORK_MARKER_KEY: Final = "kasgate:meta:network"
MAINNET: Final = "kaspa:mainnet"
NETWORK_SLUGS: Final[dict[str, str]] = {"kaspa:testnet-10": "tn10", MAINNET: "mainnet"}

_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")


class ChainMismatchError(RuntimeError):
    """A chain marker names a different Kaspa network than KASPA_NETWORK: refuse to start."""


class ChainGuardUnavailableError(RuntimeError):
    """A chain marker could not be checked on kaspa:mainnet (fail closed)."""


def network_slug(network: str) -> str:
    """`kaspa:testnet-10` -> `tn10`, `kaspa:mainnet` -> `mainnet`; any other id becomes a clean lowercase slug."""
    known = NETWORK_SLUGS.get(network)
    if known is not None:
        return known
    slug = _SLUG_RE.sub("-", network.strip().lower().removeprefix("kaspa:")).strip("-")
    if not slug:
        raise ValueError(f"cannot derive a Redis key prefix from network {network!r}")
    return slug


def redis_key_prefix(network: str) -> str:
    """Network-scoped Redis key prefix, e.g. `kasgate:tn10:` or `kasgate:mainnet:`."""
    return f"kasgate:{network_slug(network)}:"


def scoped_redis_key(network: str, *parts: str) -> str:
    """`scoped_redis_key("kaspa:mainnet", "pay", "session", sid)` -> `kasgate:mainnet:pay:session:<sid>`."""
    if not parts or any(not part for part in parts):
        raise ValueError("scoped_redis_key needs at least one non-empty key part")
    return redis_key_prefix(network) + ":".join(parts)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _unavailable(settings: Settings, what: str, exc: BaseException) -> None:
    if settings.kaspa_network == MAINNET:
        raise ChainGuardUnavailableError(
            f"chain guard: could not verify the {what} chain marker on {MAINNET}; refusing to start"
        ) from exc
    logger.warning("chain guard: could not verify the %s chain marker (starting anyway on testnet)", what, exc_info=exc)


_CLAIM_SQL: Final = "INSERT INTO chain_meta (id, network) VALUES (1, :network) ON CONFLICT (id) DO NOTHING"
# kaspa:mainnet only claims a database that never held any pre-0022 data (see the module docstring).
_MAINNET_CLAIM_SQL: Final = (
    "INSERT INTO chain_meta (id, network) SELECT 1, :network WHERE NOT ("
    "EXISTS (SELECT 1 FROM merchants) OR EXISTS (SELECT 1 FROM endpoints) OR EXISTS (SELECT 1 FROM pay_orders)"
    ") ON CONFLICT (id) DO NOTHING"
)


async def verify_db_chain_marker(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> str:
    """Claim (first boot) and assert the `chain_meta` row; returns the stored network.

    A `kaspa:mainnet` first claim is refused when the database already holds merchants, endpoints or pay_orders.
    """
    mainnet = settings.kaspa_network == MAINNET
    async with session_factory() as session, session.begin():
        await session.execute(text(_MAINNET_CLAIM_SQL if mainnet else _CLAIM_SQL), {"network": settings.kaspa_network})
        stored = (await session.execute(text("SELECT network FROM chain_meta WHERE id = 1"))).scalar_one_or_none()
    if stored is None:
        raise ChainMismatchError(
            f"chain guard: this database already holds data (merchants, endpoints or pay_orders) but has no chain "
            f"marker, so it is a legacy testnet-10 database; refusing to claim it as {settings.kaspa_network} "
            "(point DATABASE_URL at a fresh database for this network)"
        )
    if stored != settings.kaspa_network:
        raise ChainMismatchError(
            f"chain guard: this database belongs to {stored} but KASPA_NETWORK={settings.kaspa_network}; "
            "refusing to start (point DATABASE_URL at the database of this network)"
        )
    return str(stored)


async def verify_redis_chain_marker(redis_client: Redis, settings: Settings) -> str:
    """Claim (`SET NX`) and assert `kasgate:meta:network`; returns the stored network."""
    await redis_client.set(REDIS_NETWORK_MARKER_KEY, settings.kaspa_network, nx=True)
    stored = _text(await redis_client.get(REDIS_NETWORK_MARKER_KEY))
    if stored != settings.kaspa_network:
        raise ChainMismatchError(
            f"chain guard: this Redis belongs to {stored} but KASPA_NETWORK={settings.kaspa_network}; "
            "refusing to start (point REDIS_URL at the Redis of this network)"
        )
    return stored


async def verify_chain_markers(
    session_factory: async_sessionmaker[AsyncSession], redis_client: Redis, settings: Settings
) -> None:
    """App startup: assert the DB and Redis chain markers (see the module docstring). Mismatch always raises."""
    try:
        await verify_db_chain_marker(session_factory, settings)
    except ChainMismatchError:
        raise
    except (
        Exception
    ) as exc:  # asyncpg errors can surface unwrapped (e.g. InvalidCatalogNameError), not as SQLAlchemyError
        _unavailable(settings, "database", exc)
    try:
        await verify_redis_chain_marker(redis_client, settings)
    except ChainMismatchError:
        raise
    except Exception as exc:  # redis-py connection/auth/timeout errors share no single public base with OSError
        _unavailable(settings, "Redis", exc)
