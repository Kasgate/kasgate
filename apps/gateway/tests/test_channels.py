"""kasgate-channels-v1 gateway half (testnet-10): voucher path, 402 scheme, merchant API, guards, exclusions.

02's `app.channels` is replaced by `FakeBackend`, which matches the agreed interface; signature validity is faked
(`GOOD_SIG`). Every non-signature rule is enforced by the gateway itself and tested here against real PostgreSQL.
"""

import asyncio
import base64
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channel_gateway import (
    MAX_MINER_FEE_SOMPI,
    MIN_OUTPUT_SOMPI,
    close_fee,
    is_closable,
    record_channel_spend,
    voucher_cutoff_daa,
)
from app.config import Settings, get_settings
from app.models import Channel, ChannelStatus, PrepaidDebit, Settlement, Webhook, WebhookEvent
from app.schemas import HEADER_CHANNEL_VOUCHER, HEADER_PAYMENT_RESPONSE, HEADER_RECEIPT, HEADER_RESPONSE_HASH
from tests.conftest import (
    PRICE_SOMPI,
    TREASURY,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    bearer,
    seed_endpoint,
)

GOOD_SIG = "ab" * 64
BAD_SIG = "cd" * 64
COVENANT = hashlib.sha256(b"covenant-1").hexdigest()
BUYER = hashlib.sha256(b"buyer").hexdigest()
MERCHANT_PK = hashlib.sha256(b"merchant").hexdigest()
OPEN_DAA = 1_000_000
TIMEOUT_DAA = 864_000
CAPACITY = 10 * PRICE_SOMPI  # 200 KAS; price 20 KAS per call


class FakeChannelError(Exception):
    def __init__(self, code: str, http: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.http = http


class FakeVoucherRejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FakeVoucher:
    covenant_id: str
    sequence: int
    settled_sompi: int
    sig: str


@dataclass(frozen=True)
class FakeVerifiedOpen:
    covenant_id: str
    open_daa: int
    capacity_sompi: int
    script_public_key: str
    merchant_pubkey: str


@dataclass(frozen=True)
class FakeCloseBy:
    close_by_daa: int
    refund_after_daa: int
    approx_close_by: datetime


class FakeParams(BaseModel):
    network: str = "testnet-10"
    merchant_pubkey: str = MERCHANT_PK
    treasury_address: str = TREASURY
    timeout_daa: int = TIMEOUT_DAA
    min_capacity_sompi: int = 500_000_000
    max_miner_fee_sompi: int = 2_000_000
    price_sompi: int
    source_sha256: str = "76c21489e2570db2bc0ade5c46e0f6d2e6d62ce0bc3789246b26a612c71a904a"
    compiler_version: str = "kaspa 2.1.0 bundled == silverc 1.0.2 @7eb0463"
    voucher_tag: str = "KasGate-Channel-Voucher-v1"


NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@dataclass
class FakeBackend:
    channel_error: type[Exception] = FakeChannelError
    voucher_rejected: type[Exception] = FakeVoucherRejected
    checked: list[tuple[int, int, int]] = field(default_factory=list)
    open_error: Exception | None = None

    def channel_params(self, endpoint: Any, settings: Settings) -> BaseModel:
        return FakeParams(price_sompi=endpoint.price_sompi)

    async def verify_open(self, engine: Any, params: BaseModel, body: Any) -> FakeVerifiedOpen:
        if self.open_error is not None:
            raise self.open_error
        return FakeVerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=MERCHANT_PK,
        )

    def decode_voucher_header(self, value: str) -> FakeVoucher:
        try:
            data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
            return FakeVoucher(**data)
        except (ValueError, TypeError) as exc:
            raise FakeChannelError("bad_voucher_encoding", 402) from exc

    def check_voucher(self, channel: Any, voucher: Any, price_sompi: int, current_daa: int) -> object:
        self.checked.append((voucher.sequence, price_sompi, current_daa))
        if voucher.sig != GOOD_SIG:
            raise FakeVoucherRejected("bad_signature")
        return voucher

    def close_by(self, open_daa: int, timeout_daa: int, current_daa: int) -> FakeCloseBy:
        close_by_daa = open_daa + timeout_daa - 36_000
        return FakeCloseBy(
            close_by_daa=close_by_daa,
            refund_after_daa=open_daa + timeout_daa,
            approx_close_by=NOW + timedelta(seconds=(close_by_daa - current_daa) / 10),
        )

    async def run_channel_watcher(self, session_factory: Any, engine: Any, interval: float) -> None:
        return None

    def assert_channels_allowed(self, settings: Settings) -> None:
        return None


@pytest.fixture
def backend(app: FastAPI, override_settings: SettingsOverride) -> FakeBackend:
    override_settings(channels_enabled="true")
    fake = FakeBackend()
    app.state.channels_backend = fake
    return fake


def voucher_header(sequence: int, settled: int, *, sig: str = GOOD_SIG, covenant: str = COVENANT) -> dict[str, str]:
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
                last_voucher_sig=GOOD_SIG if last_sequence else None,
                status=status,
                script_public_key="00",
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
    assert close_fee(1_333_333_334) == 20_000_001  # ceil(20_000_000.01)
    assert close_fee(1_333_333_333) == 20_000_000
    assert close_fee(10**17) == 15 * 10**14
    assert not is_closable(39_999_999)
    assert is_closable(40_000_000)
    assert voucher_cutoff_daa(OPEN_DAA, TIMEOUT_DAA) == OPEN_DAA + TIMEOUT_DAA - 36_000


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


async def test_402_advertises_channel_scheme(client: httpx.AsyncClient, seeded: Seed, backend: FakeBackend) -> None:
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
        }
    ]


async def test_402_has_no_channel_scheme_when_disabled(
    client: httpx.AsyncClient, app: FastAPI, seeded: Seed, override_settings: SettingsOverride
) -> None:
    app.state.channels_backend = FakeBackend()
    override_settings(channels_enabled="false")
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert all(e["scheme"] != "kasgate-channel-v1" for e in response.json()["accepts"])
    paid = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert paid.status_code == 402
    assert paid.json()["reason"] == "channels_unavailable"


# ---------------------------------------------------------------- voucher path


async def test_valid_vouchers_sequence_and_settle_exactly(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
    upstream: Upstream,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded)
    for sequence in (1, 2, 3):
        response = await client.get("/p/weather", headers=voucher_header(sequence, sequence * PRICE_SOMPI))
        assert response.status_code == 200, response.text
        assert response.headers[HEADER_RESPONSE_HASH] == hashlib.sha256(response.content).hexdigest()
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi, row.last_voucher_sig) == (3, 3 * PRICE_SOMPI, GOOD_SIG)
    assert backend.checked == [(n, PRICE_SOMPI, stub_engine.virtual_daa_score_value) for n in (1, 2, 3)]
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
    backend: FakeBackend,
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
    backend: FakeBackend,
) -> None:
    await insert_channel(sessionmaker, seeded)
    closed = hashlib.sha256(b"closed").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=closed, status=ChannelStatus.CLOSED)
    cases = [
        (voucher_header(1, PRICE_SOMPI, sig=BAD_SIG), "bad_signature"),
        (voucher_header(1, PRICE_SOMPI, covenant="ee" * 32), "channel_not_found"),
        (voucher_header(1, PRICE_SOMPI, covenant=closed), "channel_not_open"),
        ({HEADER_CHANNEL_VOUCHER: "!!not-base64!!"}, "bad_voucher_encoding"),
        ({**voucher_header(1, PRICE_SOMPI), "X-KasGate-Prepaid": "x"}, "invalid_payment_header"),
    ]
    for headers, reason in cases:
        response = await client.get("/p/weather", headers=headers)
        assert response.status_code == 402, reason
        assert response.json()["reason"] == reason
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_voucher_for_another_endpoint_is_channel_not_found(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
) -> None:
    await insert_channel(sessionmaker, seeded)
    await seed_endpoint(sessionmaker, slug="other", address=TREASURY)
    response = await client.get("/p/other", headers=voucher_header(1, PRICE_SOMPI))
    assert response.json()["reason"] == "channel_not_found"


async def test_capacity_reserve_is_enforced_to_the_sompi(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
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
    backend: FakeBackend,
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
    backend: FakeBackend,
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
    backend: FakeBackend,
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
    backend: FakeBackend,
    stub_engine: StubEngine,
) -> None:
    from app.payments import RpcUnavailableError

    await insert_channel(sessionmaker, seeded)
    stub_engine.virtual_daa_error = RpcUnavailableError("down")
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 503
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_channel_calls_write_no_settlement_debit_or_receipt(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true", receipt_signing_key="11" * 32)
    await insert_channel(sessionmaker, seeded)
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.status_code == 200
    assert HEADER_RECEIPT not in response.headers
    assert HEADER_PAYMENT_RESPONSE not in response.headers
    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Settlement))).scalar_one() == 0
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 0


# ---------------------------------------------------------------- params, open, merchant API, watcher hook


async def test_open_inserts_only_from_verified_open_and_emits_event(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
) -> None:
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
    assert params.json()["source_sha256"].startswith("76c21489")
    body = {
        "slug": "weather",
        "funding_txid": "aa" * 32,
        "output_index": 0,
        "buyer_pubkey": BUYER,
        "capacity_sompi": CAPACITY,
    }
    backend.open_error = FakeChannelError("script_mismatch", 422)
    rejected = await client.post("/v1/channels", json=body)
    assert (rejected.status_code, rejected.json()["error"]) == (422, "script_mismatch")
    backend.open_error = None
    created = await client.post("/v1/channels", json=body)
    assert created.status_code == 201, created.text
    channel_id = created.json()["channel_id"]
    row = await channel_row(sessionmaker, channel_id)
    assert (row.open_daa, row.price_sompi, row.timeout_daa, row.status) == (
        OPEN_DAA,
        PRICE_SOMPI,
        TIMEOUT_DAA,
        ChannelStatus.OPEN,
    )
    assert (await client.post("/v1/channels", json=body)).status_code == 409
    assert await record_channel_spend_via(sessionmaker, channel_id) is True
    assert await record_channel_spend_via(sessionmaker, channel_id) is False
    async with sessionmaker() as session:
        types = sorted((await session.execute(select(WebhookEvent.event_type))).scalars())
    assert types == ["channel.closed", "channel.opened"]


async def record_channel_spend_via(maker: async_sessionmaker[AsyncSession], covenant: str) -> bool:
    async with maker() as session:
        return await record_channel_spend(session, covenant, status="closed", close_tx_id="bb" * 32)


async def test_channel_routes_unavailable_without_backend(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert (response.status_code, response.json()["error"]) == (503, "channels_unavailable")


async def test_merchant_api_list_and_latest(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    backend: FakeBackend,
    stub_engine: StubEngine,
) -> None:
    await insert_channel(sessionmaker, seeded, last_sequence=0, last_settled=0)
    refunded = hashlib.sha256(b"refunded").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=refunded)
    async with sessionmaker() as session:
        assert await record_channel_spend(session, refunded, status="refunded", close_tx_id="cc" * 32)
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
    assert item == {
        **item,
        "status": "open",
        "last_sequence": 1,
        "last_settled_sompi": PRICE_SOMPI,
        "close_fee_sompi": close_fee(PRICE_SOMPI),
        "closable": True,
        "close_by_daa": close_by_daa,
        "refund_after_daa": OPEN_DAA + TIMEOUT_DAA,
        "timeout_daa": TIMEOUT_DAA,
        "close_tx_id": None,
    }
    expected_at = NOW + timedelta(seconds=(close_by_daa - stub_engine.virtual_daa_score_value) / 10)
    assert datetime.fromisoformat(item["close_by_approx_at"]) == expected_at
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
    assert latest.json()["voucher"] == {
        "covenant_id": COVENANT,
        "sequence": 1,
        "settled_sompi": PRICE_SOMPI,
        "sig": GOOD_SIG,
    }
    empty = await client.get(f"/v1/merchant/channels/{refunded}/latest", headers=auth)
    assert empty.json()["voucher"] is None
    foreign = await client.get(f"/v1/merchant/channels/{hashlib.sha256(b'not-mine').hexdigest()}/latest", headers=auth)
    assert foreign.status_code == 404
    assert (await client.get("/v1/merchant/channels")).status_code == 401


async def test_closable_flips_at_point_four_kas(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    backend: FakeBackend,
) -> None:
    seed = await seed_endpoint(sessionmaker, slug="cheap", price_sompi=20_000_000)
    await insert_channel(sessionmaker, seed, price=20_000_000)
    auth = bearer(seed.api_key)
    for sequence, closable in ((1, False), (2, True)):
        response = await client.get("/p/cheap", headers=voucher_header(sequence, sequence * 20_000_000))
        assert response.status_code == 200
        (item,) = (await client.get("/v1/merchant/channels", headers=auth)).json()
        assert item["closable"] is closable


async def test_gateway_has_no_channel_submit_route(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    channel_routes = {(method.upper(), path) for path, ops in paths.items() if "channel" in path for method in ops}
    assert channel_routes == {
        ("GET", "/v1/channels/params"),
        ("POST", "/v1/channels"),
        ("GET", "/v1/merchant/channels"),
        ("GET", "/v1/merchant/channels/{channel_id}/latest"),
    }
