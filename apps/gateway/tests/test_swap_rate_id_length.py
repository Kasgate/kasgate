"""Swap provider fixed-rate quote tokens (rateId) longer than 128 characters are accepted up to 1024 characters."""

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import StablecoinSettlement
from app.swap.http_common import MAX_RATE_ID_CHARS, required_str
from app.swap.types import ProviderQuote, StablecoinRail, SwapQuoteError
from tests.conftest import PgServer, alembic_config
from tests.test_wave4b_swap_router import _changelly, _changenow

LONG_RATE_ID = "r" * 300  # live fixed-rate quote tokens of ~272 characters have been observed
ACCEPTED = [pytest.param(LONG_RATE_ID, id="300"), pytest.param("r" * 1024, id="1024")]


def test_rate_id_bound_is_1024() -> None:
    assert MAX_RATE_ID_CHARS == 1024
    assert StablecoinSettlement.__table__.c.rate_id.type.length == 1024  # type: ignore[attr-defined]


def _quote(rate_id: str) -> ProviderQuote:
    return ProviderQuote(
        provider="mock",
        rail=StablecoinRail.BASE_USDC,
        merchant_payout_usd=Decimal("5"),
        swap_input_sompi=1,
        rate_id=rate_id,
        valid_until=datetime.now(UTC) + timedelta(minutes=10),
        min_amount_kas=Decimal(0),
        max_amount_kas=Decimal(1000),
    )


@pytest.mark.parametrize("rate_id", ACCEPTED)
def test_provider_quote_accepts_long_rate_ids(rate_id: str) -> None:
    assert _quote(rate_id).rate_id == rate_id


def test_provider_quote_rejects_rate_id_over_1024() -> None:
    with pytest.raises(ValidationError):
        _quote("r" * 1025)


def _changenow_quote_handler(rate_id: str) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/exchange/estimated-amount"):
            body = {"fromAmount": 239.71471022, "toAmount": 5, "rateId": rate_id, "validUntil": "2099-01-01T00:00:00Z"}
            return httpx.Response(200, json=body)
        if request.url.path.endswith("/exchange/range"):
            return httpx.Response(200, json={"minAmount": 5, "maxAmount": 200000})
        return httpx.Response(404)

    return handler


def _changelly_quote_handler(rate_id: str) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        result: Any = [{"id": rate_id, "amountFrom": "239.7", "amountTo": "5", "minFrom": "2", "maxFrom": "9000"}]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

    return handler


@pytest.mark.parametrize("rate_id", ACCEPTED)
async def test_live_quote_parsing_accepts_long_rate_ids(rate_id: str) -> None:
    primary = await _changenow(_changenow_quote_handler(rate_id)).get_fixed_quote(
        rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("5")
    )
    assert primary.rate_id == rate_id
    secondary = await _changelly(_changelly_quote_handler(rate_id)).get_fixed_quote(
        rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("5")
    )
    assert secondary.rate_id == rate_id


async def test_live_quote_parsing_rejects_rate_id_over_1024() -> None:
    with pytest.raises(SwapQuoteError, match="rateId"):
        await _changenow(_changenow_quote_handler("r" * 1025)).get_fixed_quote(
            rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("5")
        )
    with pytest.raises(SwapQuoteError):
        await _changelly(_changelly_quote_handler("r" * 1025)).get_fixed_quote(
            rail=StablecoinRail.BASE_USDC, merchant_payout_usd=Decimal("5")
        )


def test_other_provider_strings_keep_the_128_char_default() -> None:
    """Order ids and deposit addresses are not quote tokens: the default 128-char bound still applies."""
    assert required_str({"id": "x" * 128}, "id") == "x" * 128
    with pytest.raises(SwapQuoteError):
        required_str({"id": "x" * 129}, "id")


# ---------------------------------------------------------------- DB persistence + migration 0027


async def _scalar(url: str, sql: str, **params: Any) -> Any:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params)).scalar()
    finally:
        await engine.dispose()


async def _execute(url: str, sql: str, **params: Any) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _rate_id_length(url: str) -> Any:
    return await _scalar(
        url,
        "SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_name = 'stablecoin_settlements' AND column_name = 'rate_id'",
    )


_ORDER_SQL = (
    "INSERT INTO pay_orders (id, session_id, merchant_id, status, reconciliation_status, settlement_asset, "
    "settlement_chain, rail, settlement_address, deposit_address, amount_usd, gross_sompi, kas_usd_rate, "
    "platform_fee_sompi, platform_fee_usd, net_settlement_sompi, net_settlement_usd, receipt_id, "
    "rate_locked_at, rate_expires_at) SELECT gen_random_uuid(), :session_id, id, 'pending', 'pending', "
    "'USDC', 'base', 'usdc:base', 'a', 'a', 5.00, 10000000000, 0.125, 150000000, 0.19, 9850000000, 12.31, "
    ":receipt_id, now(), now() FROM merchants LIMIT 1"
)
_SETTLEMENT_SQL = (
    "INSERT INTO stablecoin_settlements (id, pay_order_id, merchant_id, network, rail, provider, status, "
    "merchant_payout_usd, merchant_payout_address, buyer_refund_address, swap_deposit_address, treasury_address, "
    "swap_input_sompi, protocol_fee_sompi, total_buyer_sompi, oracle_kas_usd, oracle_sources_used, "
    "oracle_dispersion_bps, spread_bps, rate_id, quote_expires_at, swap_order_id) SELECT gen_random_uuid(), id, "
    "merchant_id, 'kaspa:testnet-10', 'base:usdc', 'mock', 'waiting', 5, '0xabc', 'kaspatest:refund', "
    "'kaspatest:deposit', 'kaspatest:treasury', 10000000000, 150000000, 10150000000, 0.125, 4, 0, 50, "
    ":rate_id, now(), :order_id FROM pay_orders WHERE session_id = :session_id"
)


async def _seed(url: str, n: str, rate_id: str) -> None:
    await _execute(url, _ORDER_SQL, session_id=f"pay_rate_{n}", receipt_id=f"rcpt_rate_{n}")
    await _execute(url, _SETTLEMENT_SQL, session_id=f"pay_rate_{n}", order_id=f"mock_rate_{n}", rate_id=rate_id)


async def test_0027_widens_rate_id_and_long_tokens_persist(pg_server: PgServer) -> None:
    url = pg_server.make_url("kasgate_0027")
    pg_server.create_database("kasgate_0027")
    config = alembic_config(url)
    await asyncio.to_thread(command.upgrade, config, "0026_stablecoin_fee_launch_tier")
    assert await _rate_id_length(url) == 128
    await asyncio.to_thread(command.upgrade, config, "0027_stablecoin_rate_id_length")
    assert await _scalar(url, "SELECT version_num FROM alembic_version") == "0027_stablecoin_rate_id_length"
    assert await _rate_id_length(url) == 1024

    await _execute(
        url,
        "INSERT INTO merchants (id, kaspa_address, display_name, api_key_hash) "
        "VALUES (gen_random_uuid(), 'a', 'm', repeat('a', 64))",
    )
    for n, rate_id in (("a", LONG_RATE_ID), ("b", "r" * 1024)):
        await _seed(url, n, rate_id)
        stored = await _scalar(
            url, "SELECT rate_id FROM stablecoin_settlements WHERE swap_order_id = :order_id", order_id=f"mock_rate_{n}"
        )
        assert stored == rate_id
    with pytest.raises(DBAPIError, match="value too long"):
        await _seed(url, "c", "r" * 1025)

    # The downgrade refuses while a long token is stored, and round-trips once the long rows are gone.
    with pytest.raises(DBAPIError, match="value too long"):
        await asyncio.to_thread(command.downgrade, config, "0026_stablecoin_fee_launch_tier")
    await _execute(url, "DELETE FROM stablecoin_settlements")
    await asyncio.to_thread(command.downgrade, config, "0026_stablecoin_fee_launch_tier")
    assert await _rate_id_length(url) == 128
    await asyncio.to_thread(command.upgrade, config, "head")
    assert await _rate_id_length(url) == 1024


@pytest.mark.parametrize("rate_id", ACCEPTED)
async def test_orm_persists_long_rate_ids(
    sessionmaker: async_sessionmaker[AsyncSession], database_url: str, rate_id: str
) -> None:
    """The ORM model round-trips a long quote token through the migrated schema."""
    n = uuid.uuid4().hex[:8]
    await _execute(
        database_url,
        "INSERT INTO merchants (id, kaspa_address, display_name, api_key_hash) "
        "VALUES (gen_random_uuid(), 'a', 'm', repeat('a', 64))",
    )
    await _seed(database_url, n, "short")
    async with sessionmaker() as db:
        row = (
            await db.execute(
                text("SELECT id FROM stablecoin_settlements WHERE swap_order_id = :o").bindparams(o=f"mock_rate_{n}")
            )
        ).scalar_one()
        settlement = await db.get(StablecoinSettlement, row)
        assert settlement is not None
        settlement.rate_id = rate_id
        await db.commit()
    async with sessionmaker() as db:
        again = await db.get(StablecoinSettlement, row)
        assert again is not None and again.rate_id == rate_id
