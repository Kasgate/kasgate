"""kasgate-channels-v1 gateway half (testnet-10): voucher path, 402 scheme, merchant API, guards, exclusions.

Runs against 02's real `app.channels` (real BIP-340 voucher signatures) and real PostgreSQL. Only the chain is faked:
`verify_open` is monkeypatched for the open route (02 tests it against a fake node and lookup).
"""

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
from app.bip340 import public_key_from_secret, sign_schnorr
from app.channel_gateway import SqlChannelStore, min_closable_settled_sompi, vault_closable, webhook_hook
from app.channels import MAX_MINER_FEE_SOMPI, ChannelError, VerifiedOpen, closable, close_fee
from app.channels.voucher import LEGACY_CLOSE_FEE_BPS, ChannelNetwork, voucher_digest
from app.config import get_settings
from app.models import Channel, ChannelStatus, Endpoint, PrepaidDebit, Settlement, Webhook, WebhookEvent
from app.schemas import HEADER_CHANNEL_VOUCHER, HEADER_PAYMENT_RESPONSE, HEADER_RECEIPT, HEADER_RESPONSE_HASH
from tests.channel_open_support import signed
from tests.conftest import (
    OTHER_ADDRESS,
    PRICE_SOMPI,
    TREASURY,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    bearer,
    seed_endpoint,
)

BUYER_SECRET = bytes.fromhex("07" * 32)
OTHER_SECRET = bytes.fromhex("09" * 32)
BUYER = public_key_from_secret(BUYER_SECRET).hex()
COVENANT = hashlib.sha256(b"covenant-1").hexdigest()
MERCHANT_PK = hashlib.sha256(b"merchant").hexdigest()
OPEN_DAA = 1_000_000
TIMEOUT_DAA = 864_000
CAPACITY = 10 * PRICE_SOMPI  # 200 KAS; price 20 KAS per call
MIN_OUTPUT_SOMPI = 20_000_000


async def set_endpoint_channels(maker: async_sessionmaker[AsyncSession], slug: str, enabled: bool = True) -> None:
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == slug).values(channels_enabled=enabled))
        await session.commit()


@pytest_asyncio.fixture
async def channels_on(
    app: FastAPI,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    await set_endpoint_channels(sessionmaker, seeded.slug, True)


def sign(covenant: str, sequence: int, settled: int, secret: bytes = BUYER_SECRET) -> str:
    digest = voucher_digest(ChannelNetwork.TESTNET_10, bytes.fromhex(covenant), sequence, settled)
    return sign_schnorr(digest, secret, bytes(32)).hex()


def voucher_header(
    sequence: int, settled: int, *, secret: bytes = BUYER_SECRET, covenant: str = COVENANT
) -> dict[str, str]:
    sig = sign(covenant, sequence, settled, secret)
    body = json.dumps(
        {"covenant_id": covenant, "sequence": sequence, "settled_sompi": settled, "sig": sig},
        separators=(",", ":"),
        sort_keys=True,
    )
    return {HEADER_CHANNEL_VOUCHER: base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")}


async def insert_channel(
    maker: async_sessionmaker[AsyncSession],
    seed: Seed,
    *,
    covenant: str = COVENANT,
    capacity: int = CAPACITY,
    price: int = PRICE_SOMPI,
    last_sequence: int = 0,
    last_settled: int = 0,
    status: ChannelStatus = ChannelStatus.OPEN,
    script_public_key: str = "00",
) -> None:
    async with maker() as session:
        session.add(
            Channel(
                covenant_id=covenant,
                slug=seed.slug,
                merchant_id=seed.merchant_id,
                buyer_pubkey=BUYER,
                capacity_sompi=capacity,
                funding_tx_id=hashlib.sha256(covenant.encode()).hexdigest(),
                output_index=0,
                open_daa=OPEN_DAA,
                timeout_daa=TIMEOUT_DAA,
                last_sequence=last_sequence,
                last_settled_sompi=last_settled,
                last_voucher_sig=sign(covenant, last_sequence, last_settled) if last_sequence else None,
                status=status,
                script_public_key=script_public_key,
                merchant_pubkey=MERCHANT_PK,
                price_sompi=price,
            )
        )
        await session.commit()


async def channel_row(maker: async_sessionmaker[AsyncSession], covenant: str = COVENANT) -> Channel:
    async with maker() as session:
        return (await session.execute(select(Channel).where(Channel.covenant_id == covenant))).scalar_one()


# ---------------------------------------------------------------- pure math


def test_close_fee_and_closable_are_exact_integer_sompi() -> None:
    assert close_fee(1) == 20_000_000
    assert close_fee(2_000_000_001) == 20_000_001  # 1.0 %: ceil(20_000_000.01)
    assert close_fee(2_000_000_000) == 20_000_000
    assert close_fee(10**17) == 10**15
    # channels opened on the earlier 1.5 % covenant keep their rate
    assert close_fee(1_333_333_334, LEGACY_CLOSE_FEE_BPS) == 20_000_001
    assert close_fee(10**17, LEGACY_CLOSE_FEE_BPS) == 15 * 10**14
    assert not closable(39_999_999)
    assert closable(40_000_000)


def test_channels_enabled_off_testnet_fails_settings_load(override_settings: SettingsOverride) -> None:
    override_settings(
        channels_enabled="true",
        kaspa_network="kaspa:mainnet",
        public_base_url="https://gw.example",
        kasgate_treasury_address="kaspa:qypvfa27xs3s0zwyqvmzh9at3jh9lmldcm4h0x6aez7sfx8xhcl7jrc7yhhmvyp",
    )
    with pytest.raises(ValidationError, match="CHANNELS_ENABLED is testnet-10 only"):
        get_settings()
    get_settings.cache_clear()


def test_channels_enabled_on_testnet_loads(override_settings: SettingsOverride) -> None:
    override_settings(channels_enabled="true")
    assert get_settings().channels_enabled is True
    override_settings(channels_enabled="false")
    assert get_settings().channels_enabled is False


# ---------------------------------------------------------------- 402 scheme


async def test_402_advertises_channel_scheme(client: httpx.AsyncClient, seeded: Seed, channels_on: None) -> None:
    response = await client.get("/p/weather")
    assert response.status_code == 402
    entries = [e for e in response.json()["accepts"] if e["scheme"] == "kasgate-channel-v1"]
    assert entries == [
        {
            "scheme": "kasgate-channel-v1",
            "network": "kaspa:testnet-10",
            "price_sompi": PRICE_SOMPI,
            "header": "X-KasGate-Channel-Voucher",
            "params_url": "/v1/channels/params?slug=weather",
            "open_url": "/v1/channels",
            "one_step_supported": True,
        }
    ]


async def test_402_has_no_channel_scheme_when_disabled(
    client: httpx.AsyncClient, app: FastAPI, seeded: Seed, override_settings: SettingsOverride
) -> None:
    override_settings(channels_enabled="false")
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert all(e["scheme"] != "kasgate-channel-v1" for e in response.json()["accepts"])
    paid = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert paid.status_code == 402
    assert paid.json()["reason"] == "channels_disabled"


# ---------------------------------------------------------------- voucher path


async def test_valid_vouchers_sequence_and_settle_exactly(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded)
    for sequence in (1, 2, 3):
        response = await client.get("/p/weather", headers=voucher_header(sequence, sequence * PRICE_SOMPI))
        assert response.status_code == 200, response.text
        assert response.headers[HEADER_RESPONSE_HASH] == hashlib.sha256(response.content).hexdigest()
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (3, 3 * PRICE_SOMPI)
    assert row.last_voucher_sig == sign(COVENANT, 3, 3 * PRICE_SOMPI)
    assert HEADER_CHANNEL_VOUCHER.lower() not in {k.lower() for k in upstream.requests[-1].headers}


@pytest.mark.parametrize(
    ("sequence", "settled", "reason"),
    [
        (1, PRICE_SOMPI, "bad_sequence"),  # replay of an accepted voucher
        (2, 2 * PRICE_SOMPI, "bad_sequence"),  # duplicate sequence
        (4, 4 * PRICE_SOMPI, "bad_sequence"),  # gap
        (3, 3 * PRICE_SOMPI - 1, "bad_amount"),  # one sompi short
        (3, 3 * PRICE_SOMPI + 1, "bad_amount"),  # one sompi over
    ],
)
async def test_replayed_stale_or_inexact_vouchers_are_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
    sequence: int,
    settled: int,
    reason: str,
) -> None:
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    before = len(upstream.requests)
    response = await client.get("/p/weather", headers=voucher_header(sequence, settled))
    assert response.status_code == 402
    body = response.json()
    assert (body["error"], body["reason"]) == ("channel_payment_rejected", reason)
    assert body["accepts"][0]["scheme"] == "kasgate-channel-v1"
    assert len(upstream.requests) == before
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (2, 2 * PRICE_SOMPI)


async def test_bad_signature_unknown_channel_closed_and_malformed_are_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    await insert_channel(sessionmaker, seeded)
    closed = hashlib.sha256(b"closed").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=closed, status=ChannelStatus.CLOSED)
    cases = [
        (voucher_header(1, PRICE_SOMPI, secret=OTHER_SECRET), "bad_signature"),
        (voucher_header(1, PRICE_SOMPI, covenant="ee" * 32), "channel_not_found"),
        (voucher_header(1, PRICE_SOMPI, covenant=closed), "channel_not_open"),
        ({HEADER_CHANNEL_VOUCHER: "!!not-base64!!"}, "bad_voucher_encoding"),
        ({**voucher_header(1, PRICE_SOMPI), "X-KasGate-Prepaid": "x"}, "invalid_payment_header"),
    ]
    for headers, reason in cases:
        response = await client.get("/p/weather", headers=headers)
        assert response.status_code == 402, reason
        assert response.json()["reason"] == reason, response.text
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_voucher_for_another_endpoint_is_channel_not_found(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    await insert_channel(sessionmaker, seeded)
    await seed_endpoint(sessionmaker, slug="other", address=TREASURY, channels_enabled=True)
    response = await client.get("/p/other", headers=voucher_header(1, PRICE_SOMPI))
    assert response.json()["reason"] == "channel_not_found"


async def test_capacity_reserve_is_enforced_to_the_sompi(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    settled = PRICE_SOMPI
    exact = settled + close_fee(settled) + MIN_OUTPUT_SOMPI + MAX_MINER_FEE_SOMPI
    await insert_channel(sessionmaker, seeded, capacity=exact)
    ok = await client.get("/p/weather", headers=voucher_header(1, settled))
    assert ok.status_code == 200, ok.text

    short = hashlib.sha256(b"short").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=short, capacity=exact - 1)
    rejected = await client.get("/p/weather", headers=voucher_header(1, settled, covenant=short))
    assert rejected.status_code == 402
    assert rejected.json()["reason"] == "over_capacity"


async def test_near_timeout_cutoff_is_exact(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded)
    cutoff = OPEN_DAA + TIMEOUT_DAA - 36_000
    stub_engine.virtual_daa_score_value = cutoff - 1
    ok = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert ok.status_code == 200, ok.text
    stub_engine.virtual_daa_score_value = cutoff
    late = await client.get("/p/weather", headers=voucher_header(2, 2 * PRICE_SOMPI))
    assert late.status_code == 402
    assert late.json()["reason"] == "too_close_to_timeout"
    assert (await channel_row(sessionmaker)).last_sequence == 1


async def test_concurrent_vouchers_are_serialized_by_the_row_lock(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    await insert_channel(sessionmaker, seeded)
    # Hold the row lock: the request must wait for it, then see the sequence this transaction committed.
    async with sessionmaker() as holder:
        await holder.execute(text("SELECT id FROM channels WHERE covenant_id = :c FOR UPDATE"), {"c": COVENANT})
        task = asyncio.create_task(client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI)))
        await asyncio.sleep(0.5)
        assert not task.done()
        await holder.execute(
            text("UPDATE channels SET last_sequence = 1, last_settled_sompi = :s WHERE covenant_id = :c"),
            {"s": PRICE_SOMPI, "c": COVENANT},
        )
        await holder.commit()
    blocked = await task
    assert blocked.status_code == 402
    assert blocked.json()["reason"] == "bad_sequence"

    racers = await asyncio.gather(
        *(client.get("/p/weather", headers=voucher_header(2, 2 * PRICE_SOMPI)) for _ in range(4))
    )
    assert sorted(r.status_code for r in racers) == [200, 402, 402, 402]
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (2, 2 * PRICE_SOMPI)


async def test_voucher_is_committed_before_upstream_and_kept_on_failure(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    upstream: Upstream,
) -> None:
    await insert_channel(sessionmaker, seeded)
    seen: list[tuple[int, int]] = []

    async def check_committed(request: httpx.Request) -> httpx.Response:
        async with sessionmaker() as other:
            row = (
                await other.execute(
                    text("SELECT last_sequence FROM channels WHERE covenant_id = :c FOR UPDATE NOWAIT"),
                    {"c": COVENANT},
                )
            ).one()
            seen.append((row[0], 1))
            await other.rollback()
        return httpx.Response(503, json={"down": True})

    upstream.handler = check_committed  # type: ignore[assignment]
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 503
    assert seen == [(1, 1)]  # committed and unlocked when upstream ran

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    upstream.handler = boom
    failed = await client.get("/p/weather", headers=voucher_header(2, 2 * PRICE_SOMPI))
    assert failed.status_code == 502
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (2, 2 * PRICE_SOMPI)


async def test_rpc_unavailable_is_503_and_keeps_state(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    stub_engine: StubEngine,
) -> None:
    from app.payments import RpcUnavailableError

    await insert_channel(sessionmaker, seeded)
    stub_engine.virtual_daa_error = RpcUnavailableError("down")
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 503
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_channel_calls_write_no_settlement_or_debit(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true", receipt_signing_key="11" * 32)
    await insert_channel(sessionmaker, seeded)
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    assert HEADER_PAYMENT_RESPONSE not in response.headers
    assert HEADER_RECEIPT in response.headers
    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Settlement))).scalar_one() == 0
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 0


# ---------------------------------------------------------------- params, open, merchant API, watcher hook


async def test_open_inserts_only_from_verified_open_and_emits_event(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    open_error: list[ChannelError] = [ChannelError("script_mismatch", 422, "funding output script differs")]

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        calls.append((params.price_sompi, body.funding_txid))
        if open_error:
            raise open_error.pop()
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    async with sessionmaker() as session:
        session.add(
            Webhook(
                merchant_id=seeded.merchant_id,
                url="https://hooks.example/k",
                event_types=["channel.opened", "channel.closed"],
                secret_encrypted=b"x",
                secret_prefix="whsec_x",
            )
        )
        await session.commit()
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.status_code == 200
    assert params.json()["source_sha256"].startswith("239012b1")  # the 1.0 % covenant
    body = signed(
        {
            "slug": "weather",
            "funding_txid": "aa" * 32,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": CAPACITY,
        },
        BUYER_SECRET,
    )
    rejected = await client.post("/v1/channels", json=body)
    assert (rejected.status_code, rejected.json()["error"]) == (422, "script_mismatch")
    created = await client.post("/v1/channels", json=body)
    assert created.status_code == 201, created.text
    channel_id = created.json()["channel_id"]
    assert created.json() == {"channel_id": channel_id, "slug": "weather", "price_sompi": PRICE_SOMPI}
    row = await channel_row(sessionmaker, channel_id)
    assert (row.open_daa, row.price_sompi, row.timeout_daa, row.status) == (
        OPEN_DAA,
        PRICE_SOMPI,
        TIMEOUT_DAA,
        ChannelStatus.OPEN,
    )
    again = await client.post("/v1/channels", json=body)
    assert again.status_code == 409
    assert again.json() == {
        "error": "channel_exists",
        "message": "this channel is already recorded",
        "slug": "weather",
        "price_sompi": PRICE_SOMPI,
    }
    assert calls[0] == (PRICE_SOMPI, "aa" * 32)
    store = SqlChannelStore(sessionmaker)
    assert [ref.covenant_id for ref in await store.list_open_channels()] == [channel_id]
    assert await store.mark_channel_spent(channel_id, "closed", "bb" * 32) is True
    assert await store.mark_channel_spent(channel_id, "refunded", "bb" * 32) is False
    assert await store.list_open_channels() == []
    await webhook_hook(sessionmaker)(
        "channel.closed", {"channel_id": channel_id, "close_tx_id": "bb" * 32, "last_settled_sompi": 0}
    )
    row = await channel_row(sessionmaker, channel_id)
    assert (row.status, row.close_tx_id) == (ChannelStatus.CLOSED, "bb" * 32)
    async with sessionmaker() as session:
        types = sorted((await session.execute(select(WebhookEvent.event_type))).scalars())
    assert types == ["channel.closed", "channel.opened"]


async def _channel_webhook(maker: async_sessionmaker[AsyncSession], merchant_id: Any, types: list[str]) -> None:
    async with maker() as session:
        session.add(
            Webhook(
                merchant_id=merchant_id,
                url="https://hooks.example/k",
                event_types=types,
                secret_encrypted=b"x",
                secret_prefix="whsec_x",
            )
        )
        await session.commit()


async def _event_payloads(maker: async_sessionmaker[AsyncSession], event_type: str) -> list[dict[str, object]]:
    async with maker() as session:
        rows = (await session.execute(select(WebhookEvent).where(WebhookEvent.event_type == event_type))).scalars()
        return [row.payload["data"] for row in rows]


async def test_close_event_is_committed_with_status_even_if_the_hook_never_runs(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed, channels_on: None
) -> None:
    """A crash after mark_channel_spent returns, before webhook_hook, must not lose the event."""
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    store = SqlChannelStore(sessionmaker)
    assert await store.mark_channel_spent(COVENANT, "closed", "bb" * 32) is True
    # Hook is deliberately not called — this is the crash window 05 flagged.
    row = await channel_row(sessionmaker)
    assert (row.status, row.close_tx_id) == (ChannelStatus.CLOSED, "bb" * 32)
    assert await _event_payloads(sessionmaker, "channel.closed") == [
        {"channel_id": COVENANT, "close_tx_id": "bb" * 32, "last_settled_sompi": 2 * PRICE_SOMPI}
    ]


async def test_hook_does_not_duplicate_a_transactional_close_or_refund_event(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed, channels_on: None
) -> None:
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, last_sequence=1, last_settled=PRICE_SOMPI)
    store = SqlChannelStore(sessionmaker)
    hook = webhook_hook(sessionmaker)
    assert await store.mark_channel_spent(COVENANT, "closed", "bb" * 32) is True
    await hook("channel.closed", {"channel_id": COVENANT, "close_tx_id": "bb" * 32, "last_settled_sompi": PRICE_SOMPI})
    closed = await _event_payloads(sessionmaker, "channel.closed")
    assert closed == [{"channel_id": COVENANT, "close_tx_id": "bb" * 32, "last_settled_sompi": PRICE_SOMPI}]

    refunded_id = hashlib.sha256(b"to-refund").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=refunded_id)
    assert await store.mark_channel_spent(refunded_id, "refunded", "cc" * 32) is True
    await hook("channel.refunded", {"channel_id": refunded_id, "close_tx_id": "cc" * 32})
    assert await _event_payloads(sessionmaker, "channel.refunded") == [
        {"channel_id": refunded_id, "close_tx_id": "cc" * 32}
    ]


async def test_mark_channel_spent_false_writes_no_event(
    sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed, channels_on: None
) -> None:
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, status=ChannelStatus.CLOSED)
    store = SqlChannelStore(sessionmaker)
    assert await store.mark_channel_spent(COVENANT, "closed", "bb" * 32) is False
    assert await store.mark_channel_spent("ff" * 32, "refunded", "cc" * 32) is False
    assert await _event_payloads(sessionmaker, "channel.closed") == []
    assert await _event_payloads(sessionmaker, "channel.refunded") == []


async def test_channel_routes_404_when_disabled(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert (response.status_code, response.json()["error"]) == (404, "channels_disabled")
    assert "gateway" in response.json()["message"]


async def test_merchant_api_list_and_latest(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded, last_sequence=0, last_settled=0)
    refunded = hashlib.sha256(b"refunded").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=refunded)
    assert await SqlChannelStore(sessionmaker).mark_channel_spent(refunded, "refunded", "cc" * 32)
    other = await seed_endpoint(sessionmaker, slug="other", address=TREASURY)
    await insert_channel(sessionmaker, other, covenant=hashlib.sha256(b"not-mine").hexdigest())

    first = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert first.status_code == 200
    auth = bearer(seeded.api_key)
    listed = await client.get("/v1/merchant/channels", headers=auth)
    assert listed.status_code == 200
    items = {item["channel_id"]: item for item in listed.json()}
    assert set(items) == {COVENANT, refunded}
    item = items[COVENANT]
    close_by_daa = OPEN_DAA + TIMEOUT_DAA - 36_000
    min_closable = min_closable_settled_sompi()
    assert item == {
        **item,
        "status": "open",
        "last_sequence": 1,
        "last_settled_sompi": PRICE_SOMPI,
        "close_fee_sompi": close_fee(PRICE_SOMPI),
        "closable": True,
        "min_closable_settled_sompi": min_closable,
        "close_by_daa": close_by_daa,
        "refund_after_daa": OPEN_DAA + TIMEOUT_DAA,
        "timeout_daa": TIMEOUT_DAA,
        "close_tx_id": None,
        "merchant_pubkey": MERCHANT_PK,
        "script_public_key": "00",
    }
    expected_at = datetime.now(UTC) + timedelta(seconds=(close_by_daa - stub_engine.virtual_daa_score_value) / 10)
    assert abs(datetime.fromisoformat(item["close_by_approx_at"]) - expected_at) < timedelta(seconds=30)
    gone = items[refunded]
    assert (gone["status"], gone["close_tx_id"], gone["close_by_approx_at"], gone["closable"]) == (
        "refunded",
        "cc" * 32,
        None,
        False,
    )
    page = await client.get("/v1/merchant/channels", headers=auth, params={"limit": 1, "offset": 1})
    assert len(page.json()) == 1

    latest = await client.get(f"/v1/merchant/channels/{COVENANT}/latest", headers=auth)
    assert latest.status_code == 200
    assert latest.json()["channel"]["merchant_pubkey"] == MERCHANT_PK
    assert latest.json()["channel"]["script_public_key"] == "00"
    assert latest.json()["voucher"] == {
        "covenant_id": COVENANT,
        "sequence": 1,
        "settled_sompi": PRICE_SOMPI,
        "sig": sign(COVENANT, 1, PRICE_SOMPI),
    }
    empty = await client.get(f"/v1/merchant/channels/{refunded}/latest", headers=auth)
    assert empty.json()["voucher"] is None
    foreign = await client.get(f"/v1/merchant/channels/{hashlib.sha256(b'not-mine').hexdigest()}/latest", headers=auth)
    assert foreign.status_code == 404
    assert (await client.get("/v1/merchant/channels")).status_code == 401


async def test_merchant_api_channel_detail(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    closed = hashlib.sha256(b"closed-detail").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=closed, last_sequence=3, last_settled=3 * PRICE_SOMPI)
    assert await SqlChannelStore(sessionmaker).mark_channel_spent(closed, "closed", "dd" * 32)
    other = await seed_endpoint(sessionmaker, slug="other-detail", address=OTHER_ADDRESS)
    foreign = hashlib.sha256(b"foreign-detail").hexdigest()
    await insert_channel(sessionmaker, other, covenant=foreign)

    auth = bearer(seeded.api_key)
    listed = {item["channel_id"]: item for item in (await client.get("/v1/merchant/channels", headers=auth)).json()}

    opened = await client.get(f"/v1/merchant/channels/{COVENANT}", headers=auth)
    assert opened.status_code == 200
    assert opened.json()["status"] == "open"
    assert opened.json()["close_tx_id"] is None
    assert opened.json()["last_sequence"] == 2
    assert opened.json()["last_settled_sompi"] == 2 * PRICE_SOMPI
    assert {k: v for k, v in opened.json().items() if k != "close_by_approx_at"} == {
        k: v for k, v in listed[COVENANT].items() if k != "close_by_approx_at"
    }

    spent = await client.get(f"/v1/merchant/channels/{closed}", headers=auth)
    assert spent.status_code == 200
    assert spent.json()["status"] == "closed"
    assert spent.json()["close_tx_id"] == "dd" * 32
    assert spent.json()["last_sequence"] == 3
    assert spent.json()["last_settled_sompi"] == 3 * PRICE_SOMPI
    assert spent.json() == listed[closed]

    missing = await client.get(f"/v1/merchant/channels/{'ee' * 32}", headers=auth)
    assert (missing.status_code, missing.json()["error"]) == (404, "channel_not_found")
    taken = await client.get(f"/v1/merchant/channels/{foreign}", headers=auth)
    assert (taken.status_code, taken.json()["error"]) == (404, "channel_not_found")
    assert (await client.get(f"/v1/merchant/channels/{COVENANT}")).status_code == 401


async def test_merchant_api_keeps_open_snapshots_after_payout_change(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    from kaspa import PrivateKey

    from app.models import Merchant

    await insert_channel(sessionmaker, seeded)
    new_address = PrivateKey("0a" * 32).to_address("testnet").to_string()
    async with sessionmaker() as session:
        merchant = await session.get(Merchant, seeded.merchant_id)
        assert merchant is not None
        merchant.kaspa_address = new_address
        await session.commit()
    auth = bearer(seeded.api_key)
    listed = await client.get("/v1/merchant/channels", headers=auth)
    assert listed.status_code == 200
    (item,) = listed.json()
    assert item["merchant_pubkey"] == MERCHANT_PK
    assert item["script_public_key"] == "00"
    latest = await client.get(f"/v1/merchant/channels/{COVENANT}/latest", headers=auth)
    assert latest.status_code == 200
    assert latest.json()["channel"]["merchant_pubkey"] == MERCHANT_PK
    assert latest.json()["channel"]["script_public_key"] == "00"
    async with sessionmaker() as session:
        assert (await session.get(Merchant, seeded.merchant_id)).kaspa_address == new_address


async def test_closable_flips_at_the_minimum_vault_close(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    channels_on: None,
) -> None:
    seed = await seed_endpoint(
        sessionmaker, slug="cheap", price_sompi=20_000_000, channels_enabled=True, address=OTHER_ADDRESS
    )
    await insert_channel(sessionmaker, seed, price=20_000_000)
    auth = bearer(seed.api_key)
    # 0.4 KAS is closable on chain, but the gateway reports closable from the 0.41 KAS minimum vault close.
    for sequence, expect_closable in ((1, False), (2, False), (3, True)):
        response = await client.get("/p/cheap", headers=voucher_header(sequence, sequence * 20_000_000))
        assert response.status_code == 200
        (item,) = (await client.get("/v1/merchant/channels", headers=auth)).json()
        assert item["closable"] is expect_closable
        assert item["min_closable_settled_sompi"] == min_closable_settled_sompi()
        assert item["closable"] is (item["last_settled_sompi"] >= item["min_closable_settled_sompi"])


async def test_endpoint_channels_default_off_even_when_global_on(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    app: FastAPI,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    await insert_channel(sessionmaker, seeded)
    unpaid = await client.get("/p/weather")
    assert unpaid.status_code == 402
    assert all(e.get("scheme") != "kasgate-channel-v1" for e in unpaid.json()["accepts"])
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert (params.status_code, params.json()["error"]) == (404, "channels_disabled")
    assert "endpoint" in params.json()["message"]
    opened = await client.post(
        "/v1/channels",
        json={
            "slug": "weather",
            "funding_txid": "aa" * 32,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": CAPACITY,
        },
    )
    assert (opened.status_code, opened.json()["error"]) == (404, "channels_disabled")
    assert "endpoint" in opened.json()["message"]
    paid = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert paid.status_code == 402
    assert paid.json()["reason"] == "channels_disabled"
    assert all(e.get("scheme") != "kasgate-channel-v1" for e in paid.json().get("accepts") or [])


async def test_opted_in_endpoint_is_offered_and_payable(
    client: httpx.AsyncClient, seeded: Seed, channels_on: None
) -> None:
    created = await client.post(
        "/v1/endpoints",
        json={
            "name": "Opted",
            "slug": "opted-in",
            "upstream_url": "https://api.upstream.test/v1",
            "price_sompi": PRICE_SOMPI,
            "channels_enabled": True,
        },
        headers=bearer(seeded.api_key),
    )
    assert created.status_code == 201, created.text
    assert created.json()["channels_enabled"] is True
    listed = await client.get("/v1/endpoints", headers=bearer(seeded.api_key))
    by_slug = {row["slug"]: row for row in listed.json()}
    assert by_slug["weather"]["channels_enabled"] is True  # opted by the channels_on fixture
    assert by_slug["opted-in"]["channels_enabled"] is True
    offer = await client.get("/p/opted-in")
    assert offer.status_code == 402
    assert any(e["scheme"] == "kasgate-channel-v1" for e in offer.json()["accepts"])
    params = await client.get("/v1/channels/params", params={"slug": "opted-in"})
    assert params.status_code == 200


async def test_global_off_with_endpoint_on_is_disabled(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    app: FastAPI,
    override_settings: SettingsOverride,
) -> None:
    await set_endpoint_channels(sessionmaker, seeded.slug, True)
    await insert_channel(sessionmaker, seeded)
    override_settings(channels_enabled="false")
    unpaid = await client.get("/p/weather")
    assert all(e.get("scheme") != "kasgate-channel-v1" for e in unpaid.json()["accepts"])
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.json()["error"] == "channels_disabled"
    assert "gateway" in params.json()["message"]
    paid = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert (paid.status_code, paid.json()["reason"]) == (402, "channels_disabled")
    created = await client.get("/v1/endpoints", headers=bearer(seeded.api_key))
    weather = next(row for row in created.json() if row["slug"] == "weather")
    assert weather["channels_enabled"] is True  # still opted in; the global flag is what blocks


async def test_endpoint_off_with_global_on_can_be_toggled(
    client: httpx.AsyncClient, seeded: Seed, sessionmaker: async_sessionmaker[AsyncSession], channels_on: None
) -> None:
    # channels_on opts weather in; turn it off through the merchant update API.
    patched = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"channels_enabled": False},
        headers=bearer(seeded.api_key),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["channels_enabled"] is False
    unpaid = await client.get("/p/weather")
    assert all(e.get("scheme") != "kasgate-channel-v1" for e in unpaid.json()["accepts"])
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.json()["error"] == "channels_disabled"
    assert "endpoint" in params.json()["message"]
    await insert_channel(sessionmaker, seeded)
    paid = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert (paid.status_code, paid.json()["reason"]) == (402, "channels_disabled")
    back = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"channels_enabled": True},
        headers=bearer(seeded.api_key),
    )
    assert back.json()["channels_enabled"] is True
    unpaid = await client.get("/p/weather")
    assert any(e["scheme"] == "kasgate-channel-v1" for e in unpaid.json()["accepts"])


async def test_min_closable_settled_is_derived_from_close_fee() -> None:
    threshold = min_closable_settled_sompi()
    assert threshold > 0
    assert threshold == 41_000_000  # the 0.41 KAS minimum vault close (fee schedule v2)
    assert not vault_closable(threshold - 1)
    assert vault_closable(threshold)
    assert closable(threshold)
    assert close_fee(threshold) == close_fee(0) or closable(threshold)


async def test_gateway_has_no_channel_submit_route(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    channel_routes = {(method.upper(), path) for path, ops in paths.items() if "channel" in path for method in ops}
    assert channel_routes == {
        ("GET", "/v1/channels/params"),
        ("POST", "/v1/channels"),
        ("GET", "/v1/merchant/channels"),
        ("GET", "/v1/merchant/channels/{channel_id}"),
        ("GET", "/v1/merchant/channels/{channel_id}/latest"),
    }
