"""Red-team of the kasgate-channels-v1 payment channels (incl. the sub-0.6 KAS channel_price_sompi path) at 15d6ffa.

Offline only: real PostgreSQL (pgserver), fakeredis, real BIP-340 vouchers and the real pinned covenant compiler; the
chain is faked. Nothing here touches a node, a wallet or a live gateway.

Conventions (as in the earlier red-team files):
- `test_hole_*` states an invariant 15d6ffa does not keep. They are `xfail(strict=True)` so the suite stays green and
  each one turns into a hard failure (XPASS) as soon as the finding is fixed, so it can then be un-marked.
- every other `test_rt_*` is a probe that held.
"""

import asyncio
import base64
import hashlib
import json
import random
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
from app.bip340 import sign_schnorr
from app.channel_gateway import SqlChannelStore, min_closable_settled_sompi
from app.channels import (
    MAX_MINER_FEE_SOMPI,
    ChannelParamsOut,
    ChannelSnapshot,
    VerifiedOpen,
    VoucherIn,
    VoucherRejected,
    channel_address,
    check_close_outputs,
    check_voucher,
    closable,
    close_fee,
    close_figures,
    expected_script_public_key,
)
from app.channels import opening as channel_opening
from app.channels.voucher import MAX_SCRIPT_INT, ChannelNetwork, VoucherError, voucher_digest
from app.models import Channel, ChannelStatus, Endpoint, WebhookEvent
from app.schemas import HEADER_CHANNEL_VOUCHER
from tests.conftest import PRICE_SOMPI, Seed, StubEngine, Upstream
from tests.test_api import bearer, endpoint_payload
from tests.test_channel_gateway import (
    BUYER,
    BUYER_SECRET,
    CAPACITY,
    COVENANT,
    OPEN_DAA,
    TIMEOUT_DAA,
    _channel_webhook,
    channel_row,
    channels_on,
    insert_channel,
    sign,
    voucher_header,
)
from tests.test_channels import FUNDING_TXID, FakeLookup, FakeNode, utxo_entry

__all__ = ["channels_on"]

MIN_OUT = 20_000_000
CHEAP = 10_000_000  # 0.1 KAS channel increment (below the 0.6 KAS on-chain floor and the 0.4 KAS closable line)
COVENANT_ID = "cd" * 32  # covenant id the faked chain reports for FUNDING_TXID:0


def raw_header(payload: dict[str, Any]) -> dict[str, str]:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return {HEADER_CHANNEL_VOUCHER: base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")}


async def set_channel_price(maker: async_sessionmaker[AsyncSession], slug: str, price: int | None) -> None:
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == slug).values(channel_price_sompi=price))
        await session.commit()


def covenant_close_fee(settled: int) -> int:
    """channel.sil, literally: pct = (settled * 15 + 999) / 1000 (integer division), fee = max(pct, FEE_FLOOR)."""
    pct = (settled * 15 + 999) // 1000
    return pct if pct > 20_000_000 else 20_000_000


# ================================================================ 1. replay and double-spend


async def test_rt_same_voucher_replayed_is_rejected_and_never_forwarded_twice(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    upstream: Upstream,
) -> None:
    await insert_channel(sessionmaker, seeded)
    header = voucher_header(1, PRICE_SOMPI)
    first = await client.get("/p/weather", headers=header)
    assert first.status_code == 200, first.text
    before = len(upstream.requests)
    for _ in range(3):
        again = await client.get("/p/weather", headers=header)
        assert again.status_code == 402
        assert again.json()["reason"] == "bad_sequence"
    assert len(upstream.requests) == before
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)


async def test_rt_voucher_cannot_be_moved_to_another_channel_of_the_same_buyer(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """Same buyer key, two channels: the digest commits to covenant_id, so relabelling a voucher fails the signature."""
    other = hashlib.sha256(b"rt-second-channel").hexdigest()
    await insert_channel(sessionmaker, seeded)
    await insert_channel(sessionmaker, seeded, covenant=other)
    sig_for_first = sign(COVENANT, 1, PRICE_SOMPI)
    moved = raw_header({"covenant_id": other, "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": sig_for_first})
    response = await client.get("/p/weather", headers=moved)
    assert response.status_code == 402
    assert response.json()["reason"] == "bad_signature"
    assert (await channel_row(sessionmaker, other)).last_sequence == 0


async def test_rt_voucher_signed_for_the_mainnet_network_byte_is_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    await insert_channel(sessionmaker, seeded)
    digest = voucher_digest(ChannelNetwork.MAINNET, bytes.fromhex(COVENANT), 1, PRICE_SOMPI)
    sig = sign_schnorr(digest, BUYER_SECRET, bytes(32)).hex()
    header = raw_header({"covenant_id": COVENANT, "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": sig})
    response = await client.get("/p/weather", headers=header)
    assert response.json()["reason"] == "bad_signature"


async def test_rt_eight_concurrent_racers_same_sequence_different_amounts_exactly_one_wins(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    upstream: Upstream,
) -> None:
    """Same seq, 4 copies of the exact voucher + 4 validly signed vouchers for other amounts, all at once."""
    await insert_channel(sessionmaker, seeded)
    headers = [voucher_header(1, PRICE_SOMPI) for _ in range(4)]
    headers += [voucher_header(1, amount) for amount in (PRICE_SOMPI - 1, PRICE_SOMPI + 1, 2 * PRICE_SOMPI, 1)]
    before = len(upstream.requests)
    results = await asyncio.gather(*(client.get("/p/weather", headers=h) for h in headers))
    assert sorted(r.status_code for r in results) == [200] + [402] * 7
    assert {r.json()["reason"] for r in results if r.status_code == 402} <= {"bad_sequence", "bad_amount"}
    assert len(upstream.requests) == before + 1
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (1, PRICE_SOMPI)


async def test_rt_concurrent_seq1_and_seq2_never_skip_or_double_count(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    await insert_channel(sessionmaker, seeded)
    batch = [voucher_header(1, PRICE_SOMPI), voucher_header(2, 2 * PRICE_SOMPI)] * 3
    results = await asyncio.gather(*(client.get("/p/weather", headers=h) for h in batch))
    accepted = sum(r.status_code == 200 for r in results)
    row = await channel_row(sessionmaker)
    assert accepted == row.last_sequence
    assert row.last_settled_sompi == row.last_sequence * PRICE_SOMPI
    assert row.last_sequence in (1, 2)


async def test_rt_same_sequence_higher_amount_after_acceptance_is_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """A buyer (or anyone holding an older voucher) cannot rewrite an accepted sequence, up or down."""
    await insert_channel(sessionmaker, seeded)
    assert (await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))).status_code == 200
    for settled in (PRICE_SOMPI + 1, 2 * PRICE_SOMPI, PRICE_SOMPI - 1):
        response = await client.get("/p/weather", headers=voucher_header(1, settled))
        assert response.json()["reason"] == "bad_sequence"
    row = await channel_row(sessionmaker)
    assert row.last_voucher_sig == sign(COVENANT, 1, PRICE_SOMPI)


# ================================================================ 2. stale, out-of-order and malformed vouchers


@pytest.mark.parametrize(
    ("sequence", "settled", "reason"),
    [
        (1, 1 * PRICE_SOMPI, "bad_sequence"),  # stale (lower than last)
        (3, 3 * PRICE_SOMPI, "bad_sequence"),  # same as last
        (5, 5 * PRICE_SOMPI, "bad_sequence"),  # gap
        (4, 3 * PRICE_SOMPI, "bad_amount"),  # settled not increasing
        (4, 2 * PRICE_SOMPI, "bad_amount"),  # settled decreasing
        (4, 4 * PRICE_SOMPI - 1, "bad_amount"),  # 1 sompi short
        (4, 4 * PRICE_SOMPI + 1, "bad_amount"),  # 1 sompi over
        (4, CAPACITY + 1, "bad_amount"),  # above capacity is still caught by the exact-amount rule first
    ],
)
async def test_rt_out_of_order_and_inexact_vouchers(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    sequence: int,
    settled: int,
    reason: str,
) -> None:
    await insert_channel(sessionmaker, seeded, last_sequence=3, last_settled=3 * PRICE_SOMPI)
    response = await client.get("/p/weather", headers=voucher_header(sequence, settled))
    assert response.status_code == 402
    assert response.json()["reason"] == reason
    row = await channel_row(sessionmaker)
    assert (row.last_sequence, row.last_settled_sompi) == (3, 3 * PRICE_SOMPI)


GOOD_SIG = "ab" * 64


@pytest.mark.parametrize(
    "payload",
    [
        {"covenant_id": COVENANT, "sequence": 0, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": -1, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 2**63, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 2**64 + 1, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": 0, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": -PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": 2**63, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": True, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1.0, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": "1", "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": str(PRICE_SOMPI), "sig": GOOD_SIG},
        {"covenant_id": COVENANT.upper(), "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG.upper()},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": GOOD_SIG, "extra": 1},
        {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": PRICE_SOMPI},
    ],
    ids=[
        "seq-0",
        "seq-negative",
        "seq-2^63",
        "seq-above-u64",
        "settled-0",
        "settled-negative",
        "settled-2^63",
        "seq-bool",
        "seq-float",
        "seq-string",
        "settled-string",
        "covenant-uppercase",
        "sig-uppercase",
        "extra-field",
        "missing-sig",
    ],
)
async def test_rt_malformed_voucher_fields_are_bad_voucher_encoding(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    payload: dict[str, Any],
) -> None:
    await insert_channel(sessionmaker, seeded)
    response = await client.get("/p/weather", headers=raw_header(payload))
    assert response.status_code == 402
    assert response.json()["reason"] == "bad_voucher_encoding", response.text
    assert (await channel_row(sessionmaker)).last_sequence == 0


async def test_rt_non_canonical_encodings_of_a_valid_voucher_are_rejected(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """Whitespace, key order, padding and std-base64 variants of a validly signed voucher: none may be accepted."""
    await insert_channel(sessionmaker, seeded)
    good = {"covenant_id": COVENANT, "sequence": 1, "settled_sompi": PRICE_SOMPI, "sig": sign(COVENANT, 1, PRICE_SOMPI)}
    canonical = json.dumps(good, separators=(",", ":"), sort_keys=True).encode()
    variants = [
        base64.urlsafe_b64encode(json.dumps(good, sort_keys=True).encode()).decode().rstrip("="),  # spaces
        base64.urlsafe_b64encode(json.dumps(good, separators=(",", ":")).encode()).decode().rstrip("="),  # key order
        base64.urlsafe_b64encode(canonical).decode() + ("=" if len(canonical) % 3 else ""),  # padded
        base64.urlsafe_b64encode(canonical).decode().rstrip("=") + "\n",
        base64.urlsafe_b64encode(canonical.replace(b'"sequence":1', b'"sequence":1.0')).decode().rstrip("="),
    ]
    for value in variants:
        if value == base64.urlsafe_b64encode(canonical).decode().rstrip("="):
            continue
        response = await client.get("/p/weather", headers={HEADER_CHANNEL_VOUCHER: value})
        assert response.status_code in (400, 402), value
        if response.status_code == 402:
            assert response.json()["reason"] == "bad_voucher_encoding", value
    assert (await channel_row(sessionmaker)).last_sequence == 0


def test_rt_check_voucher_capacity_rule_rejects_settled_above_capacity_and_at_the_edge() -> None:
    snap = ChannelSnapshot(
        covenant_id=COVENANT,
        buyer_pubkey=BUYER,
        capacity_sompi=500_000_000,
        open_daa=OPEN_DAA,
        timeout_daa=TIMEOUT_DAA,
        last_sequence=0,
        last_settled_sompi=0,
        status="open",
    )
    for settled in (500_000_000, 500_000_001, MAX_SCRIPT_INT):
        voucher = VoucherIn(covenant_id=COVENANT, sequence=1, settled_sompi=settled, sig=sign(COVENANT, 1, settled))
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snap, voucher, settled, OPEN_DAA)
        assert err.value.code == "over_capacity"


# ================================================================ 3. close and refund safety


async def test_rt_double_close_and_close_then_refund_transition_exactly_once(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    store = SqlChannelStore(sessionmaker)
    results = await asyncio.gather(
        store.mark_channel_spent(COVENANT, "closed", "c1" * 32),
        store.mark_channel_spent(COVENANT, "closed", "c2" * 32),
        store.mark_channel_spent(COVENANT, "refunded", "c3" * 32),
    )
    assert sorted(results) == [False, False, True]
    row = await channel_row(sessionmaker)
    assert row.status is not ChannelStatus.OPEN
    async with sessionmaker() as session:
        events = (
            await session.execute(
                select(func.count())
                .select_from(WebhookEvent)
                .where(WebhookEvent.event_type.in_(["channel.closed", "channel.refunded"]))
            )
        ).scalar_one()
    assert events == 1
    after = await client.get("/p/weather", headers=voucher_header(3, 3 * PRICE_SOMPI))
    assert after.json()["reason"] == "channel_not_open"
    assert (await channel_row(sessionmaker)).last_sequence == 2


async def test_rt_vouchers_after_an_onchain_close_are_accepted_until_the_watcher_pass(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """LOW (by design, merchant-side risk): the gateway only learns of a close from the 60 s watcher, so vouchers sent
    after the merchant's close tx is in a block keep being served, and channel.closed reports the DB's last_settled
    (which then exceeds what the close tx actually paid)."""
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    # The merchant closes on chain with voucher 2 here; the watcher has not run yet.
    late = await client.get("/p/weather", headers=voucher_header(3, 3 * PRICE_SOMPI))
    assert late.status_code == 200
    assert await SqlChannelStore(sessionmaker).mark_channel_spent(COVENANT, "closed", "c1" * 32)
    async with sessionmaker() as session:
        event = (
            await session.execute(select(WebhookEvent).where(WebhookEvent.event_type == "channel.closed"))
        ).scalar_one()
    assert event.payload["data"]["last_settled_sompi"] == 3 * PRICE_SOMPI  # on chain only 2 * PRICE was paid


def test_rt_close_below_min_closable_is_refused_and_threshold_is_exact() -> None:
    threshold = min_closable_settled_sompi()
    assert threshold == 40_000_000
    for settled in (1, CHEAP, threshold - 1):
        assert not closable(settled)
        with pytest.raises(VoucherError) as err:
            close_figures(settled)
        assert err.value.code == "close_infeasible"
    figures = close_figures(threshold)
    assert (figures.merchant_output_sompi, figures.treasury_output_sompi) == (MIN_OUT, MIN_OUT)


def test_rt_close_outputs_reject_any_one_sompi_shift() -> None:
    for settled in (40_000_000, 1_333_333_333, 1_333_333_334, 7 * PRICE_SOMPI + 3):
        fig = close_figures(settled)
        check_close_outputs(settled, fig.merchant_output_sompi, fig.treasury_output_sompi)
        for merchant, treasury in (
            (fig.merchant_output_sompi + 1, fig.treasury_output_sompi - 1),
            (fig.merchant_output_sompi - 1, fig.treasury_output_sompi + 1),
            (fig.merchant_output_sompi - 1, fig.treasury_output_sompi),
            (fig.merchant_output_sompi, fig.treasury_output_sompi - 1),
        ):
            with pytest.raises(VoucherError):
                check_close_outputs(settled, merchant, treasury)


async def test_rt_voucher_window_ends_before_the_refund_window_with_a_lagging_node(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    stub_engine: StubEngine,
) -> None:
    """The cutoff is open_daa + timeout - 36000, so a node lagging < 1 h cannot let a voucher in after refund opens."""
    await insert_channel(sessionmaker, seeded)
    stub_engine.virtual_daa_score_value = OPEN_DAA + TIMEOUT_DAA  # refund window already open on chain
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.json()["reason"] == "too_close_to_timeout"
    stub_engine.virtual_daa_score_value = OPEN_DAA + TIMEOUT_DAA - 36_000 - 1
    assert (await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))).status_code == 200


# ================================================================ 4. fee handling on close


def test_rt_close_fee_equals_the_covenant_integer_formula() -> None:
    rng = random.Random(1515)  # noqa: S311
    samples = [1, 39_999_999, 40_000_000, 1_333_333_332, 1_333_333_333, 1_333_333_334, 1_333_333_400, 10**12 + 1]
    samples += [rng.randrange(1, 10**15) for _ in range(5000)]
    for settled in samples:
        assert close_fee(settled) == covenant_close_fee(settled), settled
        fig = close_figures(settled) if closable(settled) else None
        if fig is not None:
            assert fig.merchant_output_sompi + fig.treasury_output_sompi == settled
            assert fig.treasury_output_sompi >= 20_000_000


def test_rt_every_gateway_accepted_voucher_gives_a_three_output_close_within_the_miner_fee_cap() -> None:
    """The gateway's capacity reserve (settled + fee + 0.2 KAS + max_miner_fee <= capacity) means the covenant's
    3-output branch is always taken for an accepted voucher: buyer change >= remainder - 2_000_000 >= 0.2 KAS + fee,
    so the miner fee is capped at 2_000_000 and no change is ever burnt (the 2-output form is unreachable)."""
    rng = random.Random(42)  # noqa: S311
    for _ in range(200):
        price = rng.choice([1, CHEAP, 60_000_000, PRICE_SOMPI, rng.randrange(1, 10**9)])
        calls = rng.randrange(1, 50)
        settled = price * calls
        capacity = settled + close_fee(settled) + MIN_OUT + MAX_MINER_FEE_SOMPI + rng.choice([0, 0, 1, 10**6])
        snap = ChannelSnapshot(
            covenant_id=COVENANT,
            buyer_pubkey=BUYER,
            capacity_sompi=max(capacity, 500_000_000),
            open_daa=OPEN_DAA,
            timeout_daa=TIMEOUT_DAA,
            last_sequence=calls - 1,
            last_settled_sompi=settled - price,
            status="open",
        )
        sig = "00" * 64  # the capacity rule runs before the signature check; a bad_signature means it passed
        voucher = VoucherIn(covenant_id=COVENANT, sequence=calls, settled_sompi=settled, sig=sig)
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snap, voucher, price, OPEN_DAA)
        assert err.value.code == "bad_signature"
        remainder = snap.capacity_sompi - settled
        assert remainder - MAX_MINER_FEE_SOMPI >= MIN_OUT  # covenant 3-output branch
        assert remainder - MAX_MINER_FEE_SOMPI >= MIN_OUT + close_fee(settled)


def test_rt_script_integer_bound_for_the_fee_computation() -> None:
    """INFO: the covenant computes settled * 15 + 999 in signed 64-bit script numbers, which overflows above this
    settled amount (~6.15e9 KAS). The gateway's rules (MAX_SCRIPT_INT) allow larger values; unreachable on testnet-10
    with any realistic capacity, recorded so a mainnet review keeps the bound in mind."""
    bound = (MAX_SCRIPT_INT - 999) // 15
    assert bound == 614_891_469_123_651_653
    assert close_fee(bound + 1) == covenant_close_fee(bound + 1)  # Python has no overflow; the script would


# ================================================================ 5. the sub-0.6 KAS channel price


async def test_rt_sub_threshold_increment_serves_calls_that_cannot_be_closed(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    upstream: Upstream,
) -> None:
    """01 ruling 4 accepts sub-threshold vouchers. With channel_price_sompi < 0.4 KAS that means a buyer can take
    ceil(0.4 KAS / increment) - 1 calls per channel, stop, and refund the whole capacity after the timeout: the
    merchant cannot broadcast any close for them. 0.1 KAS -> 3 uncollectable calls; 1 sompi -> 39_999_999."""
    await insert_channel(sessionmaker, seeded, capacity=500_000_000, price=CHEAP)
    before = len(upstream.requests)
    for n in (1, 2, 3):
        response = await client.get("/p/weather", headers=voucher_header(n, n * CHEAP))
        assert response.status_code == 200, response.text
        assert not closable(n * CHEAP)
    assert len(upstream.requests) == before + 3
    response = await client.get(f"/v1/merchant/channels/{COVENANT}", headers=bearer(seeded))
    assert response.json()["closable"] is False
    assert (await client.get("/p/weather", headers=voucher_header(4, 4 * CHEAP))).status_code == 200
    assert closable(4 * CHEAP)
    assert -(-min_closable_settled_sompi() // CHEAP) - 1 == 3
    assert -(-min_closable_settled_sompi() // 1) - 1 == 39_999_999


async def test_rt_open_channel_keeps_its_snapshot_through_price_changes_at_the_voucher_path(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    await set_channel_price(sessionmaker, seeded.slug, CHEAP)
    await insert_channel(sessionmaker, seeded, price=CHEAP)
    await set_channel_price(sessionmaker, seeded.slug, 3 * CHEAP)
    assert (await client.get("/p/weather", headers=voucher_header(1, CHEAP))).status_code == 200
    wrong = await client.get("/p/weather", headers=voucher_header(2, CHEAP + 3 * CHEAP))
    assert wrong.json()["reason"] == "bad_amount"
    # The rejection's accepts entry quotes the endpoint's CURRENT increment (for new channels), not this channel's
    # snapshot; the message carries the exact expected settled amount.
    assert wrong.json()["accepts"][0]["price_sompi"] == 3 * CHEAP
    assert str(2 * CHEAP) in wrong.json()["message"]
    await set_channel_price(sessionmaker, seeded.slug, None)
    assert (await client.get("/p/weather", headers=voucher_header(2, 2 * CHEAP))).status_code == 200


@pytest.mark.xfail(strict=True, reason="LOW (#69, still applies): channel_price_sompi accepts non-int JSON")
@pytest.mark.parametrize("value", ["1000000", 1000000.0, True], ids=["string", "float", "bool"])
async def test_hole_l_channel_price_write_rejects_non_int_json(
    client: httpx.AsyncClient, seeded: Seed, value: object
) -> None:
    """PATCH channel_price_sompi with "1000000", 1000000.0 or true is 200 and stored as 1000000 / 1000000 / 1 sompi
    (lax coercion on EndpointUpdate; voucher and open bodies are strict). Merchant-side only."""
    response = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"channel_price_sompi": value}, headers=bearer(seeded)
    )
    assert response.status_code == 422, (
        f"{value!r} -> {response.status_code} {response.json().get('channel_price_sompi')}"
    )


# ================================================================ holes


async def _second_channel_endpoint(client: httpx.AsyncClient, seeded: Seed, slug: str, price: int) -> None:
    created = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug=slug, channels_enabled=True, channel_price_sompi=price),
        headers=bearer(seeded),
    )
    assert created.status_code == 201, created.text


def _chain_with_buyer_funding(params: ChannelParamsOut, capacity: int) -> FakeNode:
    spk = expected_script_public_key(params, bytes.fromhex(BUYER)).hex()
    return FakeNode(by_address={channel_address(params, bytes.fromhex(BUYER)): [utxo_entry(spk, amount=capacity)]})


async def _nosleep(_: float) -> None:
    return None


def _use_fake_chain(monkeypatch: pytest.MonkeyPatch, node: FakeNode) -> None:
    real = channel_opening.verify_open

    async def chain_verify(_node: Any, _lookup: Any, params: ChannelParamsOut, body: Any) -> VerifiedOpen:
        return await real(node, FakeLookup(), params, body, wait_seconds=0.0, sleep=_nosleep)

    monkeypatch.setattr(channel_gateway, "verify_open", chain_verify)


def _open_body(slug: str, capacity: int = CAPACITY) -> dict[str, Any]:
    return {
        "slug": slug,
        "funding_txid": FUNDING_TXID,
        "output_index": 0,
        "buyer_pubkey": BUYER,
        "capacity_sompi": capacity,
    }


async def test_rt_channel_script_does_not_bind_the_slug_or_the_price(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """Root cause of the hijack hole below: two endpoints of one merchant compile the byte-identical covenant."""
    await _second_channel_endpoint(client, seeded, "rt-other", CHEAP)
    a = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    b = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=rt-other")).json())
    assert a.price_sompi != b.price_sompi
    assert expected_script_public_key(a, bytes.fromhex(BUYER)) == expected_script_public_key(b, bytes.fromhex(BUYER))


@pytest.mark.xfail(strict=True, reason="FINDING M1: anyone can register a buyer's funded outpoint under another slug")
async def test_hole_m1_third_party_cannot_register_a_funded_channel_under_another_slug(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /v1/channels is unauthenticated and the covenant has no slug in it. The buyer's x-only key is public (it
    is the P2PK key of the funding tx's input in the SDK) and capacity/outpoint are on chain, so a third party can
    register the funding outpoint first under ANY other channel-enabled slug of the same merchant. The buyer's own
    POST then gets 409 channel_exists, which both SDKs treat as success, and every voucher on the intended slug is
    402 channel_not_found: capacity locked until the ~1 day refund. The snapshot price is the other slug's."""
    await _second_channel_endpoint(client, seeded, "rt-other", CHEAP)
    a = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(a, CAPACITY))

    squatter = await client.post("/v1/channels", json=_open_body("rt-other"))
    buyer = await client.post("/v1/channels", json=_open_body("weather"))
    paid = await client.get("/p/weather", headers=voucher_header(1, a.price_sompi, covenant=COVENANT_ID))
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT_ID))).scalar_one()
    assert squatter.status_code != 201, (
        f"squatter 201 -> buyer {buyer.status_code} {buyer.json().get('error')}, "
        f"voucher {paid.status_code} {paid.json().get('reason')}, row slug={row.slug} price={row.price_sompi}"
    )
    assert buyer.status_code == 201
    assert paid.status_code == 200


@pytest.mark.xfail(strict=True, reason="FINDING M2: open snapshots the price at POST time, unseen by the buyer")
async def test_hole_m2_price_change_between_params_and_open_is_detectable_by_the_buyer(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK signs with the price from GET params (record.price_sompi). POST /v1/channels re-reads the CURRENT
    increment and snapshots that; the 201 only says {channel_id}, and ChannelOpenIn has no price to pin. A
    channel_price_sompi PATCH (or a later SDK `register` recovery after a 409 not_found_retry) between the two
    calls leaves a channel on which every SDK voucher is 402 bad_amount until the refund."""
    await set_channel_price(sessionmaker, seeded.slug, CHEAP)
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    assert seen.price_sompi == CHEAP
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(seen, CAPACITY))
    await set_channel_price(sessionmaker, seeded.slug, 2 * CHEAP)  # merchant edit while the funding tx confirms

    opened = await client.post("/v1/channels", json=_open_body("weather"))
    assert opened.status_code == 201, opened.text
    sdk_voucher = await client.get("/p/weather", headers=voucher_header(1, seen.price_sompi, covenant=COVENANT_ID))
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT_ID))).scalar_one()
    assert row.price_sompi == seen.price_sompi or opened.json().get("price_sompi") == row.price_sompi, (
        f"snapshot {row.price_sompi} != params {seen.price_sompi}; 201 body {opened.json()}; "
        f"SDK voucher -> {sdk_voucher.status_code} {sdk_voucher.json().get('reason')}"
    )
