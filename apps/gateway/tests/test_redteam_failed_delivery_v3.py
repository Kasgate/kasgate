"""Red-team follow-up of PR #3 at e27163d: L1/L2/I1/I2 fixes, extra cursor edges, residual unsigned disclosure,
and that the credits/status queries can use ix_prepaid_ledger_entries_credit_balance_created.

Adapted to origin/main at 8b07865: public GET /v1/prepaid/balance is spendable-only, the deposit quote no longer
returns or names the balance, and an unsigned refunds/challenge no longer defaults to or names the refundable total.
"""

import re
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import Select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.refunds import _credit_summary, decode_credit_status_cursor
from app.schemas import BuyerCreditStatus
from tests.conftest import PAYER_ADDRESS, Seed, SettingsOverride, Upstream, make_asgi_client, seed_endpoint
from tests.test_prepaid import CREDIT_SOMPI, add_endpoint, fund
from tests.test_redteam_failed_delivery_v2 import (
    STATUS,
    _challenge,
    _credit_n,
    _page,
    _public_key,
    _raw_cursor,
)
from tests.test_refunds import signed


@pytest.fixture
async def shop(sessionmaker: async_sessionmaker[AsyncSession]) -> Seed:
    seed = await seed_endpoint(sessionmaker)
    await add_endpoint(sessionmaker, seed.merchant_id, "cheap")
    return seed


INDEX = "ix_prepaid_ledger_entries_credit_balance_created"
LEDGER_TABLE = "prepaid_ledger_entries"
# pg_get_indexdef / pg_indexes.indexdef always renders this exact key list (column
# order and DESC). The catalog check below requires this clause as a whole, not
# the column names independently.
INDEX_KEYS = "(balance_id, created_at DESC, id DESC)"
INDEX_COLUMNS = (("balance_id", "ASC"), ("created_at", "DESC"), ("id", "DESC"))
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


async def _assert_credit_index_definition(session: AsyncSession) -> str:
    """The partial index exists and is exactly (balance_id, created_at DESC, id DESC)."""
    indexdef = (
        await session.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"), {"n": INDEX})
    ).scalar_one()
    assert isinstance(indexdef, str), indexdef
    assert INDEX_KEYS in indexdef, indexdef
    assert re.search(r"WHERE\s+\(.*failed_delivery_credit", indexdef) is not None, indexdef
    columns = (
        await session.execute(
            text(
                """
                SELECT a.attname,
                       CASE WHEN (ix.indoption[u.ord - 1] & 1) = 1 THEN 'DESC' ELSE 'ASC' END AS sort
                FROM pg_index ix
                JOIN pg_class idx ON idx.oid = ix.indexrelid
                JOIN pg_namespace ns ON ns.oid = idx.relnamespace
                JOIN unnest(ix.indkey) WITH ORDINALITY AS u(attnum, ord) ON true
                JOIN pg_class tbl ON tbl.oid = ix.indrelid
                JOIN pg_attribute a ON a.attrelid = tbl.oid AND a.attnum = u.attnum
                WHERE ns.nspname = 'public' AND idx.relname = :n
                ORDER BY u.ord
                """
            ),
            {"n": INDEX},
        )
    ).all()
    assert tuple((row[0], row[1]) for row in columns) == INDEX_COLUMNS, columns
    return indexdef


async def _drop_competing_ledger_indexes(session: AsyncSession) -> list[str]:
    """Drop every index on prepaid_ledger_entries except INDEX (rolled back by the caller).

    Enumerated from pg_index, not a hard-coded competitor list: PR #63 dropped only
    ix_prepaid_ledger_entries_balance_id, and CI run 47192199557 then chose
    ix_prepaid_ledger_entries_credit_tx_id (Index Scan + Filter on balance_id).
    Under ``enable_seqscan = off`` any leftover index, including the primary key,
    can serve these queries as a filter scan, so the primary key and unique
    indexes are dropped too. This takes ACCESS EXCLUSIVE; see the test's warning.
    """
    rows = (
        await session.execute(
            text(
                """
                SELECT c.relname AS indexname, con.contype, con.conname
                FROM pg_class t
                JOIN pg_namespace ns ON ns.oid = t.relnamespace
                JOIN pg_index ix ON ix.indrelid = t.oid
                JOIN pg_class c ON c.oid = ix.indexrelid
                LEFT JOIN pg_constraint con ON con.conindid = ix.indexrelid
                WHERE ns.nspname = 'public' AND t.relname = :table
                """
            ),
            {"table": LEDGER_TABLE},
        )
    ).mappings()
    dropped: list[str] = []
    for row in rows:
        name = str(row["indexname"])
        if name == INDEX:
            continue
        assert _IDENT.match(name), name
        if row["contype"] is not None:
            conname = str(row["conname"])
            assert _IDENT.match(conname), conname
            await session.execute(text(f"ALTER TABLE {LEDGER_TABLE} DROP CONSTRAINT {conname}"))
        else:
            await session.execute(text(f"DROP INDEX {name}"))
        dropped.append(name)
    leftover = set(
        (
            await session.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = :t"),
                {"t": LEDGER_TABLE},
            )
        ).scalars()
    )
    assert leftover == {INDEX}, leftover
    return dropped


def _is_ledger_select(statement: object) -> bool:
    if not isinstance(statement, Select):
        return False
    return any(getattr(froms, "name", None) == LEDGER_TABLE for froms in statement.get_final_froms())


async def _held_credit_plans(
    session: AsyncSession,
    *,
    merchant_id: uuid.UUID,
    public_key: str,
    limit: int,
    cursor_at: datetime,
    cursor_id: uuid.UUID,
) -> tuple[str, str]:
    """EXPLAIN the real ``_credit_summary`` count and keyset page queries.

    Sequential scans are disabled and every competing index is dropped for this
    transaction (rolled back by the caller), so ``INDEX`` is the only access
    method left. A regression that drops ``INDEX``, changes its keys, or changes
    the query so the partial index cannot serve it still fails.
    """
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    await _drop_competing_ledger_indexes(session)
    plans: list[str] = []
    orig = session.execute

    async def execute(statement: object, *args: object, **kwargs: object) -> object:
        if _is_ledger_select(statement):
            connection = await session.connection()
            compiled = statement.compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True})
            explained = await connection.execute(text("EXPLAIN " + str(compiled)))
            plans.append("\n".join(row[0] for row in explained))
        return await orig(statement, *args, **kwargs)

    session.execute = execute  # type: ignore[method-assign]
    try:
        await _credit_summary(
            session,
            merchant_id,
            public_key,
            limit=limit,
            before_created_at=cursor_at,
            before_id=cursor_id,
        )
    finally:
        session.execute = orig  # type: ignore[method-assign]
    if len(plans) != 2:
        raise AssertionError(f"expected count and page EXPLAIN from _credit_summary, got {len(plans)}: {plans!r}")
    return plans[0], plans[1]


def _plan_uses_index(plan: str, name: str) -> bool:
    return name in plan and ("Index Scan" in plan or "Index Only Scan" in plan)


# ================================================================ L1: overflow edges and nonce


OVERFLOW_STAMPS = (
    "9999-12-31T23:59:59-01:00",
    "0001-01-01T00:00:00+01:00",
    "9999-12-31T23:59:59.999999-14:00",  # UTC lands in year 10000
    "0001-01-01T00:00:00+14:00",  # UTC lands in year 0
    "9999-12-31T23:59:59.999999-23:59",
    "0001-01-01T00:00:00.000001+00:01",  # just across the year-0 boundary
)


@pytest.mark.parametrize("stamp", OVERFLOW_STAMPS)
def test_held_decode_maps_overflow_and_underflow_stamps_to_none(stamp: str) -> None:
    token = _raw_cursor(stamp, uuid.uuid4(), uuid.uuid4(), "ab" * 32)
    assert decode_credit_status_cursor(token) is None


@pytest.mark.parametrize(
    "stamp",
    [
        "0000-01-01T00:00:00+00:00",
        "10000-01-01T00:00:00+00:00",
        "9999-12-31T23:59:59-25:00",
        "not-a-time",
    ],
)
def test_held_decode_maps_unparseable_stamps_to_none(stamp: str) -> None:
    token = _raw_cursor(stamp, uuid.uuid4(), uuid.uuid4(), "ab" * 32)
    assert decode_credit_status_cursor(token) is None


@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00"])
def test_held_decode_accepts_utc_year_bounds(stamp: str) -> None:
    mid, key = uuid.uuid4(), "ab" * 32
    parsed = decode_credit_status_cursor(_raw_cursor(stamp, mid, mid, key))
    assert parsed is not None and parsed[1] == mid and parsed[3] == key


@pytest.mark.parametrize("stamp", OVERFLOW_STAMPS)
async def test_held_overflow_cursors_are_invalid_cursor_and_do_not_burn_the_nonce(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, stamp: str
) -> None:
    await _credit_n(client, upstream, 1)
    challenge = await _challenge(client)
    token = _raw_cursor(stamp, uuid.uuid4(), shop.merchant_id, _public_key(PAYER_ADDRESS))
    bad = await client.post(STATUS, json={**signed(challenge), "before": token})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_cursor", (stamp, bad.text)
    assert "credits" not in bad.json()
    ok = await client.post(STATUS, json=signed(challenge))
    assert ok.status_code == 200, ok.text
    assert BuyerCreditStatus.model_validate(ok.json()).credit_count == 1


async def test_held_a_cursor_at_the_utc_year_bounds_is_200_not_500(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream
) -> None:
    """A well-formed cursor at datetime.min/max UTC is just an empty or full window, never a 500."""
    await _credit_n(client, upstream, 1)
    key = _public_key(PAYER_ADDRESS)
    early = _raw_cursor("0001-01-01T00:00:00+00:00", uuid.UUID(int=0), shop.merchant_id, key)
    late = _raw_cursor("9999-12-31T23:59:59+00:00", uuid.UUID(int=(1 << 128) - 1), shop.merchant_id, key)
    empty = BuyerCreditStatus.model_validate((await _page(client, before=early, limit=100)).json())
    assert empty.credit_count == 1 and empty.credits == [] and empty.next_cursor is None
    full = BuyerCreditStatus.model_validate((await _page(client, before=late, limit=100)).json())
    assert full.credit_count == 1 and len(full.credits) == 1 and full.next_cursor is None


# ================================================================ L2 residuals (unsigned disclosure)


async def test_held_unsigned_public_balance_and_deposit_quote_do_not_disclose_credit(
    client: httpx.AsyncClient,
    shop: Seed,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    """Unsigned GET /balance returns only spendable_sompi and expires_at. The deposit quote has no balance
    field, and a cap rejection does not name the balance, the cap, or the credit."""
    await fund(client)
    await _credit_n(client, upstream, 1)
    async with make_asgi_client(client, "198.51.100.9") as stranger:
        balance = await stranger.get("/v1/prepaid/balance", params={"slug": "cheap", "payer_address": PAYER_ADDRESS})
        quote = await stranger.post(
            "/v1/prepaid/deposits/quote",
            json={"slug": "cheap", "payer_address": PAYER_ADDRESS, "amount_sompi": 20_000_000_000},
        )
        override_settings(prepaid_max_balance_sompi=60_000_000)
        cap = await stranger.post(
            "/v1/prepaid/deposits/quote",
            json={"slug": "cheap", "payer_address": PAYER_ADDRESS, "amount_sompi": 20_000_000_000},
        )
    body = balance.json()
    assert balance.status_code == 200, balance.text
    for field in (
        "credit_balance_sompi",
        "credited_sompi",
        "refundable_sompi",
        "deposited_sompi",
        "balance_sompi",
        "merchant_id",
        "payer_address",
    ):
        assert body[field] is None, field
    assert int(body["spendable_sompi"]) > 0
    assert quote.status_code == 201, quote.text
    quoted = quote.json()
    assert "balance_sompi" not in quoted and "credit_balance_sompi" not in quoted
    assert cap.status_code == 422 and cap.json()["error"] == "prepaid_cap_exceeded", cap.text
    assert str(CREDIT_SOMPI) not in cap.text
    assert str(body["spendable_sompi"]) not in cap.text


async def test_held_an_unsigned_refunds_challenge_does_not_name_refundable(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream
) -> None:
    """A default unsigned request is refund_amount_required. 422/409 errors do not name the refundable total.
    The credits challenge amount is always 0 and carries no spendable or refundable fields."""
    await fund(client)
    await _credit_n(client, upstream, 1)
    too_big_amount = 10**15
    async with make_asgi_client(client, "198.51.100.10") as stranger:
        default = await stranger.post(
            "/v1/prepaid/refunds/challenge", json={"slug": "cheap", "payer_address": PAYER_ADDRESS}
        )
        too_small = await stranger.post(
            "/v1/prepaid/refunds/challenge",
            json={"slug": "cheap", "payer_address": PAYER_ADDRESS, "amount_sompi": 1},
        )
        too_big = await stranger.post(
            "/v1/prepaid/refunds/challenge",
            json={"slug": "cheap", "payer_address": PAYER_ADDRESS, "amount_sompi": too_big_amount},
        )
        credits = await stranger.post(
            "/v1/prepaid/credits/challenge", json={"slug": "cheap", "payer_address": PAYER_ADDRESS}
        )
    assert default.status_code == 422 and default.json()["error"] == "refund_amount_required", default.text
    assert str(CREDIT_SOMPI) not in default.text
    assert too_small.status_code == 422 and too_small.json()["error"] == "refund_too_small", too_small.text
    assert str(CREDIT_SOMPI) not in too_small.text
    assert too_big.status_code == 409 and too_big.json()["error"] == "insufficient_balance", too_big.text
    assert str(CREDIT_SOMPI) not in too_big.text
    assert str(too_big_amount) not in too_big.text
    assert credits.status_code == 201 and credits.json()["amount_sompi"] == "0", credits.text
    assert "spendable_sompi" not in credits.json() and "refundable_sompi" not in credits.json()


# ================================================================ I2: the partial index serves page and count


async def test_held_credits_status_count_and_page_queries_use_the_credit_balance_created_index(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Both queries in _credit_summary (the total count, and the keyset page) can use the partial index.

    ACCESS EXCLUSIVE: this test drops every other index on prepaid_ledger_entries,
    including the primary key, inside a transaction that is always rolled back.
    Those DDL statements take ACCESS EXCLUSIVE locks. It must not run under
    pytest-xdist against a shared database.
    """
    ids = await _credit_n(client, upstream, 12)
    reply = await _page(client, limit=5)
    status = BuyerCreditStatus.model_validate(reply.json())
    cursor_at = status.credits[-1].created_at
    cursor_id = status.credits[-1].credit_id
    async with sessionmaker() as session:
        await session.begin()
        try:
            await _assert_credit_index_definition(session)
            count_plan, page_plan = await _held_credit_plans(
                session,
                merchant_id=shop.merchant_id,
                public_key=_public_key(PAYER_ADDRESS),
                limit=5,
                cursor_at=cursor_at,
                cursor_id=cursor_id,
            )
        finally:
            await session.rollback()
    assert _plan_uses_index(count_plan, INDEX), count_plan
    assert _plan_uses_index(page_plan, INDEX), page_plan
    assert len(ids) == 12
