"""HTTP + SQL tests for GET /v1/statement (KasRelay Phase 3 a2)."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channels import close_figures
from app.models import (
    PREPAID_DEBIT_DEBITED,
    Channel,
    ChannelStatus,
    Endpoint,
    PrepaidBalance,
    PrepaidDebit,
    PrepaidDeposit,
    PriceCurrency,
    Settlement,
    SettlementStatus,
)
from app.schemas import compute_fee_split
from app.statement import StatementRowType
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, PAYER_ADDRESS, PRICE_SOMPI, TREASURY, Seed, seed_endpoint

SPLIT = compute_fee_split(PRICE_SOMPI)
CLOSE_SETTLED = 200_000_000
CLOSE_FIGURES = close_figures(CLOSE_SETTLED)


def bearer(seed: Seed) -> dict[str, str]:
    return {"Authorization": f"Bearer {seed.api_key}"}


def hx(n: int) -> str:
    return f"{n:064x}"


async def get_statement(client: httpx.AsyncClient, seed: Seed, **params: Any) -> httpx.Response:
    return await client.get("/v1/statement", params=params, headers=bearer(seed))


def body(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()


async def add_settlement(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    *,
    tx: str,
    at: datetime,
    status: SettlementStatus = SettlementStatus.SETTLED,
    endpoint_id: uuid.UUID | None = None,
) -> None:
    async with maker() as session:
        session.add(
            Settlement(
                tx_id=tx,
                endpoint_id=endpoint_id or seed.endpoint_id,
                merchant_id=seed.merchant_id,
                network="kaspa:testnet-10",
                payer_address=PAYER_ADDRESS,
                merchant_address=MERCHANT_ADDRESS,
                treasury_address=TREASURY,
                amount_sompi=PRICE_SOMPI,
                merchant_amount_sompi=SPLIT.merchant_sompi,
                fee_amount_sompi=SPLIT.fee_sompi,
                status=status,
                request_method="GET",
                request_path="/p/weather",
                upstream_status_code=200,
                payment_nonce=uuid.uuid4().hex,
                created_at=at,
                settled_at=at if status is SettlementStatus.SETTLED else None,
            )
        )
        await session.commit()


async def add_endpoint(
    maker: async_sessionmaker[AsyncSession], seed: Seed, slug: str, agent_roles: list[str] | None = None
) -> uuid.UUID:
    async with maker() as session:
        endpoint = Endpoint(
            merchant_id=seed.merchant_id,
            slug=slug,
            name=slug,
            upstream_url="https://api.upstream.test/v1",
            price_currency=PriceCurrency.KAS,
            price_sompi=PRICE_SOMPI,
            allowed_methods=["GET"],
            agent_roles=list(agent_roles or []),
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)
        return endpoint.id


async def add_prepaid(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    *,
    tx: str,
    at: datetime,
    endpoint_id: uuid.UUID | None = None,
    debit_amounts: tuple[int, ...] = (),
    payer_key: str = "ab" * 32,
) -> None:
    debited = sum(debit_amounts)
    async with maker() as session:
        settlement = Settlement(
            tx_id=tx,
            endpoint_id=endpoint_id or seed.endpoint_id,
            merchant_id=seed.merchant_id,
            network="kaspa:testnet-10",
            payer_address=PAYER_ADDRESS,
            merchant_address=MERCHANT_ADDRESS,
            treasury_address=TREASURY,
            amount_sompi=PRICE_SOMPI,
            merchant_amount_sompi=SPLIT.merchant_sompi,
            fee_amount_sompi=SPLIT.fee_sompi,
            status=SettlementStatus.SETTLED,
            request_method="GET",
            request_path="/p/weather",
            upstream_status_code=200,
            payment_nonce=uuid.uuid4().hex,
            created_at=at,
            settled_at=at,
        )
        session.add(settlement)
        await session.flush()
        balance = PrepaidBalance(
            merchant_id=seed.merchant_id,
            payer_address=PAYER_ADDRESS,
            payer_public_key=payer_key,
            deposited_sompi=SPLIT.merchant_sompi,
            debited_sompi=debited,
            balance_sompi=SPLIT.merchant_sompi - debited,
        )
        session.add(balance)
        await session.flush()
        session.add(
            PrepaidDeposit(
                balance_id=balance.id,
                merchant_id=seed.merchant_id,
                settlement_id=settlement.id,
                tx_id=tx,
                payer_address=PAYER_ADDRESS,
                deposit_sompi=PRICE_SOMPI,
                fee_sompi=SPLIT.fee_sompi,
                credit_sompi=SPLIT.merchant_sompi,
                created_at=at,
            )
        )
        for index, amount in enumerate(debit_amounts):
            session.add(
                PrepaidDebit(
                    balance_id=balance.id,
                    merchant_id=seed.merchant_id,
                    endpoint_id=endpoint_id or seed.endpoint_id,
                    nonce=uuid.uuid4().hex,
                    payer_address=PAYER_ADDRESS,
                    amount_sompi=amount,
                    status=PREPAID_DEBIT_DEBITED,
                    request_method="GET",
                    request_path="/p/weather",
                    upstream_status_code=200,
                    created_at=at + timedelta(minutes=index + 1),
                )
            )
        await session.commit()


async def add_channel(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    *,
    covenant: str,
    close_tx: str,
    at: datetime,
    status: ChannelStatus,
    last_settled: int,
    slug: str | None = None,
) -> None:
    async with maker() as session:
        session.add(
            Channel(
                covenant_id=covenant,
                slug=slug or seed.slug,
                merchant_id=seed.merchant_id,
                buyer_pubkey="11" * 32,
                merchant_pubkey="22" * 32,
                capacity_sompi=max(last_settled, 40_000_000),
                funding_tx_id=hashlib.sha256(covenant.encode()).hexdigest(),
                output_index=0,
                open_daa=1,
                timeout_daa=1000,
                last_settled_sompi=last_settled,
                status=status,
                close_tx_id=close_tx,
                script_public_key="00",
                price_sompi=PRICE_SOMPI,
                created_at=at,
                updated_at=at,
            )
        )
        await session.commit()


def _window(start: datetime, end: datetime) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


# ---------------------------------------------------------------- auth & validation


async def test_statement_requires_auth(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/statement")).status_code == 401


async def test_bad_query_params_are_422(client: httpx.AsyncClient, seeded: Seed) -> None:
    now = datetime.now(UTC)
    headers = bearer(seeded)
    assert (await client.get("/v1/statement?limit=0", headers=headers)).status_code == 422
    assert (await client.get("/v1/statement?limit=1000", headers=headers)).status_code == 422
    assert (await client.get("/v1/statement?offset=-1", headers=headers)).status_code == 422
    assert (await client.get("/v1/statement?offset=9223372036854775808", headers=headers)).status_code == 422
    assert (await client.get("/v1/statement?offset=9223372036854775807", headers=headers)).status_code == 200
    assert (await client.get("/v1/statement?kind=research", headers=headers)).status_code == 422
    assert (await client.get("/v1/statement?slug=INVALID", headers=headers)).status_code == 422
    bad = await client.get(
        "/v1/statement",
        params={"start": now.isoformat(), "end": (now - timedelta(days=1)).isoformat()},
        headers=headers,
    )
    assert bad.status_code == 422


async def test_mixed_naive_and_aware_period_is_not_500(client: httpx.AsyncClient, seeded: Seed) -> None:
    """Naive start + aware end (and the reverse) must match analytics: 200 after UTC normalize, never 500."""
    headers = bearer(seeded)
    naive_then_z = await client.get(
        "/v1/statement?start=2026-01-01T00:00:00&end=2026-01-02T00:00:00Z",
        headers=headers,
    )
    assert naive_then_z.status_code == 200, naive_then_z.text
    period = body(naive_then_z)
    assert period["period_start"].startswith("2026-01-01T00:00:00")
    assert period["period_end"].startswith("2026-01-02T00:00:00")

    z_then_naive = await client.get(
        "/v1/statement?start=2026-01-01T00:00:00Z&end=2026-01-02T00:00:00",
        headers=headers,
    )
    assert z_then_naive.status_code == 200, z_then_naive.text
    reversed_period = body(z_then_naive)
    assert reversed_period["period_start"].startswith("2026-01-01T00:00:00")
    assert reversed_period["period_end"].startswith("2026-01-02T00:00:00")

    # After normalize, start is not before end.
    inverted = await client.get(
        "/v1/statement?start=2026-01-02T00:00:00&end=2026-01-01T00:00:00Z",
        headers=headers,
    )
    assert inverted.status_code == 422


# ---------------------------------------------------------------- row types & prepaid spend-down


async def test_each_row_type_and_close_amounts_match_close_figures(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    mid = start + timedelta(hours=1)
    later = start + timedelta(hours=2)
    end = start + timedelta(days=1)
    await add_settlement(sessionmaker, seeded, tx=hx(1), at=mid)
    await add_prepaid(sessionmaker, seeded, tx=hx(2), at=later, debit_amounts=())
    await add_channel(
        sessionmaker,
        seeded,
        covenant=hx(81),
        close_tx=hx(41),
        at=start + timedelta(minutes=30),
        status=ChannelStatus.CLOSED,
        last_settled=CLOSE_SETTLED,
    )
    await add_channel(
        sessionmaker,
        seeded,
        covenant=hx(82),
        close_tx=hx(42),
        at=start + timedelta(minutes=10),
        status=ChannelStatus.REFUNDED,
        last_settled=100_000_000,
    )
    await add_settlement(sessionmaker, seeded, tx=hx(9), at=mid, status=SettlementStatus.PENDING)
    payload = body(await get_statement(client, seeded, **_window(start, end)))
    types = [row["type"] for row in payload["rows"]]
    assert types == [
        StatementRowType.PREPAID_DEPOSIT,
        StatementRowType.ON_CHAIN_SETTLEMENT,
        StatementRowType.CHANNEL_CLOSE,
        StatementRowType.CHANNEL_REFUND,
    ]
    by_type = {row["type"]: row for row in payload["rows"]}
    assert by_type["on_chain_settlement"]["gross_sompi"] == PRICE_SOMPI
    assert by_type["on_chain_settlement"]["fee_sompi"] == SPLIT.fee_sompi
    assert by_type["on_chain_settlement"]["net_sompi"] == SPLIT.merchant_sompi
    assert by_type["on_chain_settlement"]["channel_id"] is None
    close = by_type["channel_close"]
    assert close["gross_sompi"] == CLOSE_FIGURES.settled_sompi
    assert close["fee_sompi"] == CLOSE_FIGURES.close_fee_sompi
    assert close["net_sompi"] == CLOSE_FIGURES.merchant_output_sompi
    assert close["channel_id"] == hx(81)
    assert close["last_settled_sompi"] == CLOSE_SETTLED
    refund = by_type["channel_refund"]
    assert (refund["gross_sompi"], refund["fee_sompi"], refund["net_sompi"]) == (0, 0, 0)
    assert refund["last_settled_sompi"] == 100_000_000
    assert payload["totals"]["row_count"] == 4
    assert payload["totals"]["gross_sompi"] == PRICE_SOMPI * 2 + CLOSE_FIGURES.settled_sompi
    assert payload["totals"]["fee_sompi"] == SPLIT.fee_sompi * 2 + CLOSE_FIGURES.close_fee_sompi
    assert payload["totals"]["net_sompi"] == SPLIT.merchant_sompi * 2 + CLOSE_FIGURES.merchant_output_sompi


async def test_prepaid_deposit_then_debits_counted_once(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 10, 1, tzinfo=UTC)
    at = start + timedelta(hours=1)
    end = start + timedelta(days=2)
    await add_prepaid(
        sessionmaker,
        seeded,
        tx=hx(21),
        at=at,
        debit_amounts=(20_000_000, 40_000_000),
        payer_key="cd" * 32,
    )
    payload = body(await get_statement(client, seeded, **_window(start, end)))
    assert [row["type"] for row in payload["rows"]] == ["prepaid_deposit"]
    row = payload["rows"][0]
    assert row["tx_id"] == hx(21)
    assert row["gross_sompi"] == PRICE_SOMPI
    assert row["fee_sompi"] == SPLIT.fee_sompi
    assert row["net_sompi"] == SPLIT.merchant_sompi
    assert payload["totals"] == {
        "row_count": 1,
        "gross_sompi": PRICE_SOMPI,
        "fee_sompi": SPLIT.fee_sompi,
        "net_sompi": SPLIT.merchant_sompi,
    }
    assert all(row["type"] != "on_chain_settlement" for row in payload["rows"])
    assert payload["totals"]["gross_sompi"] != PRICE_SOMPI * 2


# ---------------------------------------------------------------- filters, window, paging, isolation


async def test_slug_and_kaspa_node_kind_filters(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 9, 1, tzinfo=UTC)
    at = start + timedelta(hours=1)
    end = start + timedelta(days=1)
    node_id = await add_endpoint(sessionmaker, seeded, "node-feed", ["kaspa-node"])
    await add_settlement(sessionmaker, seeded, tx=hx(3), at=at)
    await add_settlement(sessionmaker, seeded, tx=hx(4), at=at + timedelta(minutes=1), endpoint_id=node_id)
    only_weather = body(await get_statement(client, seeded, slug="weather", **_window(start, end)))
    assert [row["slug"] for row in only_weather["rows"]] == ["weather"]
    assert only_weather["totals"]["row_count"] == 1
    only_node = body(await get_statement(client, seeded, kind="kaspa-node", **_window(start, end)))
    assert [row["slug"] for row in only_node["rows"]] == ["node-feed"]
    assert only_node["totals"]["row_count"] == 1
    both = body(await get_statement(client, seeded, slug="node-feed", kind="kaspa-node", **_window(start, end)))
    assert [row["tx_id"] for row in both["rows"]] == [hx(4)]
    mismatched = body(await get_statement(client, seeded, slug="weather", kind="kaspa-node", **_window(start, end)))
    assert mismatched["rows"] == []
    assert mismatched["totals"] == {"row_count": 0, "gross_sompi": 0, "fee_sompi": 0, "net_sompi": 0}


async def test_window_is_half_open_and_defaults_to_30_days(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    now = datetime.now(UTC)
    start = now - timedelta(days=2)
    end = now - timedelta(days=1)
    await add_settlement(sessionmaker, seeded, tx=hx(5), at=start)
    await add_settlement(sessionmaker, seeded, tx=hx(6), at=end)
    windowed = body(await get_statement(client, seeded, **_window(start, end)))
    assert [row["tx_id"] for row in windowed["rows"]] == [hx(5)]
    await add_settlement(sessionmaker, seeded, tx=hx(7), at=now - timedelta(days=29))
    await add_settlement(sessionmaker, seeded, tx=hx(8), at=now - timedelta(days=31))
    default = body(await get_statement(client, seeded))
    ids = {row["tx_id"] for row in default["rows"]}
    assert hx(7) in ids
    assert hx(8) not in ids
    period_start = datetime.fromisoformat(default["period_start"])
    period_end = datetime.fromisoformat(default["period_end"])
    assert period_end - period_start == timedelta(days=30)


async def test_paging_limit_1_totals_cover_full_period(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    for index in range(3):
        await add_settlement(sessionmaker, seeded, tx=hx(11 + index), at=start + timedelta(hours=index + 1))
    expected_totals = {
        "row_count": 3,
        "gross_sompi": PRICE_SOMPI * 3,
        "fee_sompi": SPLIT.fee_sompi * 3,
        "net_sompi": SPLIT.merchant_sompi * 3,
    }
    pages = []
    for offset in (0, 1, 2):
        payload = body(await get_statement(client, seeded, limit=1, offset=offset, **_window(start, end)))
        assert payload["limit"] == 1
        assert payload["offset"] == offset
        assert payload["totals"] == expected_totals
        assert len(payload["rows"]) == 1
        pages.append(payload["rows"][0]["tx_id"])
    assert pages == [hx(13), hx(12), hx(11)]
    empty = body(await get_statement(client, seeded, limit=1, offset=3, **_window(start, end)))
    assert empty["rows"] == []
    assert empty["totals"] == expected_totals


async def test_foreign_merchant_slug_is_empty_and_rows_are_excluded(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 7, 1, tzinfo=UTC)
    at = start + timedelta(hours=1)
    end = start + timedelta(days=1)
    other = await seed_endpoint(sessionmaker, slug="foreign-feed", address=OTHER_ADDRESS)
    await add_settlement(sessionmaker, seeded, tx=hx(14), at=at)
    await add_settlement(sessionmaker, other, tx=hx(15), at=at)
    mine = body(await get_statement(client, seeded, **_window(start, end)))
    assert [row["tx_id"] for row in mine["rows"]] == [hx(14)]
    assert mine["totals"]["row_count"] == 1
    foreign_slug = body(await get_statement(client, seeded, slug="foreign-feed", **_window(start, end)))
    assert foreign_slug["rows"] == []
    assert foreign_slug["totals"] == {"row_count": 0, "gross_sompi": 0, "fee_sompi": 0, "net_sompi": 0}
    unknown = body(await get_statement(client, seeded, slug="unknown-slug", **_window(start, end)))
    assert unknown["rows"] == []
    assert unknown["totals"] == {"row_count": 0, "gross_sompi": 0, "fee_sompi": 0, "net_sompi": 0}
    others = body(await get_statement(client, other, **_window(start, end)))
    assert [row["tx_id"] for row in others["rows"]] == [hx(15)]


async def test_infeasible_close_is_data_error_500(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    start = datetime(2026, 6, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    await add_channel(
        sessionmaker,
        seeded,
        covenant=hx(83),
        close_tx=hx(43),
        at=start + timedelta(hours=1),
        status=ChannelStatus.CLOSED,
        last_settled=39_999_999,
    )
    response = await get_statement(client, seeded, **_window(start, end))
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "statement data error" in detail
    assert hx(83) in detail
    assert "close_infeasible" in detail
    # Still a 500 when the infeasible row would be off the page, so totals cannot omit it.
    paged = await get_statement(client, seeded, limit=1, offset=10, **_window(start, end))
    assert paged.status_code == 500
