"""GET /v1/public/feed: public, zero-PII feed of settled KasGate Pay payments."""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PayOrder
from tests.conftest import MERCHANT_ADDRESS, seed_endpoint

FEED = "/v1/public/feed"
ITEM_KEYS = {"txid", "rail", "timestamp", "amount_sompi", "settlement_asset", "settlement_network"}
T0 = datetime(2026, 12, 19, 8, 0, 0, 335_000, tzinfo=UTC)
PRIVATE_VALUES = {
    "merchant_id": None,
    "order_id": "ORDER-SECRET-1",
    "invoice_id": "INV-SECRET-1",
    "payer_address": "kaspatest:payersecretaddress",
}


@pytest.fixture(autouse=True)
async def _clean_orders(sessionmaker: async_sessionmaker[AsyncSession]) -> Any:
    yield
    async with sessionmaker() as db:
        await db.execute(text("TRUNCATE pay_orders CASCADE"))
        await db.commit()


async def _merchant(maker: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    seed = await seed_endpoint(maker, slug="feed-" + uuid.uuid4().hex[:8])
    return seed.merchant_id


async def _add(
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    *,
    minutes: int,
    txid: str | None,
    status: str = "settled",
    demo: bool = False,
    settled: bool = True,
    asset: str = "KAS",
    chain: str = "kaspa",
    gross: int = 5_000_000_000,
) -> str:
    session_id = "pay_" + uuid.uuid4().hex
    settled_at = T0 + timedelta(minutes=minutes) if settled else None
    async with maker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id=session_id,
                merchant_id=merchant_id,
                order_id=PRIVATE_VALUES["order_id"],
                invoice_id=PRIVATE_VALUES["invoice_id"],
                status=status,
                reconciliation_status=("stablecoin_settled" if asset != "KAS" else "kas_confirmed")
                if status == "settled"
                else "pending",
                demo=demo,
                merchant_authenticated=True,
                settlement_asset=asset,
                settlement_chain=chain,
                rail=f"{asset.lower()}:{chain}",
                settlement_address=MERCHANT_ADDRESS,
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("10.00"),
                gross_sompi=gross,
                kas_usd_rate=Decimal("0.05"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=gross,
                net_settlement_usd=Decimal("10.00"),
                payer_address=PRIVATE_VALUES["payer_address"],
                kas_tx_id=txid,
                receipt_id="rcpt_" + uuid.uuid4().hex,
                rate_locked_at=T0,
                rate_expires_at=T0 + timedelta(minutes=15),
                settled_at=settled_at,
            )
        )
        await db.commit()
    return session_id


def _tx(n: int) -> str:
    return f"{n:064x}"


def _decode(cursor: str) -> dict[str, Any]:
    data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    assert isinstance(data, dict)
    return data


async def _seed_mixed(maker: async_sessionmaker[AsyncSession]) -> list[str]:
    m = await _merchant(maker)
    txids = [_tx(i + 1) for i in range(5)]
    await _add(maker, m, minutes=0, txid=txids[0])
    await _add(maker, m, minutes=1, txid=txids[1], asset="USDC", chain="base")
    await _add(maker, m, minutes=2, txid=txids[2], asset="USDT", chain="bnb")
    await _add(maker, m, minutes=2, txid=txids[3], asset="USDT", chain="solana")  # same settled_at: txid tiebreak
    await _add(maker, m, minutes=3, txid=txids[4])
    # Excluded rows
    await _add(maker, m, minutes=4, txid=_tx(90), demo=True)
    await _add(maker, m, minutes=0, txid=None, status="pending", settled=False)
    await _add(maker, m, minutes=5, txid=_tx(91), status="pending")
    await _add(maker, m, minutes=6, txid=None)
    await _add(maker, m, minutes=7, txid=_tx(92), settled=False)
    return txids


async def test_feed_items_are_exactly_the_public_allowlist(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    txids = await _seed_mixed(sessionmaker)
    r = await client.get(FEED)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"network", "items", "next_cursor", "has_more"}
    assert body["network"] == "kaspa:testnet-10"
    assert [i["txid"] for i in body["items"]] == [txids[4], txids[3], txids[2], txids[1], txids[0]]
    for item in body["items"]:
        assert set(item) == ITEM_KEYS
        assert isinstance(item["amount_sompi"], int)
        assert item["timestamp"].endswith("Z")
    assert body["items"][0] == {
        "txid": txids[4],
        "rail": "kas:kaspa",
        "timestamp": "2026-12-19T08:03:00.335Z",
        "amount_sompi": 5_000_000_000,
        "settlement_asset": "KAS",
        "settlement_network": "kaspa",
    }
    assert {(i["rail"], i["settlement_asset"], i["settlement_network"]) for i in body["items"]} == {
        ("kas:kaspa", "KAS", "kaspa"),
        ("usdc:base", "USDC", "base"),
        ("usdt:bnb", "USDT", "bnb"),
        ("usdt:solana", "USDT", "solana"),
    }
    assert body["has_more"] is False and body["next_cursor"] is None
    lowered = r.text.lower()
    for secret in (
        "order-secret",
        "inv-secret",
        "payersecret",
        "session",
        "merchant",
        "receipt",
        "provider",
        "internal_swap_vendor",
        "internal_swap_vendor_alt",
        "address",
        "pay_",
    ):
        assert secret not in lowered, secret


async def test_newest_first_pagination(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    txids = await _seed_mixed(sessionmaker)
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        body = (await client.get(FEED, params=params)).json()
        pages += 1
        seen += [i["txid"] for i in body["items"]]
        if body["next_cursor"] is not None:
            decoded = _decode(body["next_cursor"])
            assert set(decoded) == {"settled_at", "txid"}
            assert decoded["txid"] == body["items"][-1]["txid"]
        if not body["has_more"]:
            assert body["next_cursor"] is None
            break
        cursor = body["next_cursor"]
        assert pages < 10
    assert pages == 3
    assert seen == [txids[4], txids[3], txids[2], txids[1], txids[0]]


async def test_since_walks_forward_oldest_first(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    txids = await _seed_mixed(sessionmaker)
    since = "2026-12-19T08:01:00.335Z"
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"since": since, "limit": 2}
        if cursor:
            params["cursor"] = cursor
        r = await client.get(FEED, params=params)
        assert r.status_code == 200, r.text
        body = r.json()
        seen += [i["txid"] for i in body["items"]]
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]
    assert seen == [txids[1], txids[2], txids[3], txids[4]]  # since is inclusive, txids[0] is older


async def test_since_accepts_offsets_and_normalizes_to_utc(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    txids = await _seed_mixed(sessionmaker)
    r = await client.get(FEED, params={"since": "2026-12-19T15:03:00.335+07:00"})
    assert r.status_code == 200, r.text
    assert [i["txid"] for i in r.json()["items"]] == [txids[4]]


@pytest.mark.parametrize("limit", [0, 101, -1, "abc"])
async def test_limit_out_of_range(client: httpx.AsyncClient, limit: Any) -> None:
    r = await client.get(FEED, params={"limit": limit})
    assert r.status_code == 422


async def test_limit_bounds_ok(client: httpx.AsyncClient) -> None:
    assert (await client.get(FEED, params={"limit": 1})).status_code == 200
    assert (await client.get(FEED, params={"limit": 100})).status_code == 200


@pytest.mark.parametrize("since", ["yesterday", "2026-12-19T08:00:00", "2026-12-19", "2026-13-01T00:00:00Z", ""])
async def test_invalid_since(client: httpx.AsyncClient, since: str) -> None:
    r = await client.get(FEED, params={"since": since})
    assert r.status_code == 422, r.text


def _b64(payload: Any) -> str:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "!!!",
        _b64(b"not json"),
        _b64(["2026-12-19T08:00:00Z", _tx(1)]),
        _b64({"settled_at": "2026-12-19T08:00:00.000000Z"}),
        _b64({"settled_at": "2026-12-19T08:00:00.000000Z", "txid": _tx(1), "session_id": "pay_x"}),
        _b64({"settled_at": "2026-12-19T08:00:00", "txid": _tx(1)}),
        _b64({"settled_at": "2026-12-19T08:00:00Z", "txid": "pay_0123"}),
        _b64({"settled_at": "2026-12-19T08:00:00Z", "txid": 5}),
        base64.b64encode(b"\xff\xfe").decode(),
    ],
)
async def test_malformed_cursor(client: httpx.AsyncClient, cursor: str) -> None:
    r = await client.get(FEED, params={"cursor": cursor})
    assert r.status_code == 422, (cursor, r.text)


async def test_headers_cache_and_public_cors(client: httpx.AsyncClient) -> None:
    r = await client.get(FEED, headers={"Origin": "https://indexer.example"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=5"
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers
    pre = await client.options(
        FEED,
        headers={
            "Origin": "https://indexer.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert pre.status_code == 204
    assert pre.headers["access-control-allow-origin"] == "*"
    # Other routes keep the configured allow-list.
    # /v1/directory is a public discovery route (wildcard CORS); authenticated routes keep the configured allow list.
    other = await client.get("/v1/endpoints", headers={"Origin": "https://indexer.example"})
    assert "access-control-allow-origin" not in other.headers


async def test_empty_feed(client: httpx.AsyncClient) -> None:
    body = (await client.get(FEED)).json()
    assert body == {"network": "kaspa:testnet-10", "items": [], "next_cursor": None, "has_more": False}
