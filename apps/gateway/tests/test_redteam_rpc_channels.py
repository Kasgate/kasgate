"""Red-team of the kasgate-channels-v1 payment channels (incl. the sub-0.6 KAS channel_price_sompi path) at 15d6ffa.

Offline only: real PostgreSQL (pgserver), fakeredis, real BIP-340 vouchers and the real pinned covenant compiler; the
chain is faked. Nothing here touches a node, a wallet or a live gateway.

05's file from rt/rpc-channel-redteam (ed6fb91f). The strict xfails for findings M1, M2 and L (channel_price_sompi
strictness) are fixed on fix/rpc-channel-redteam and are now ordinary `test_rt_*` tests, as are the probes for
01's ruling 3 (0.4 KAS channel price floor), finding 5 (no vouchers after an on-chain close) and finding 6 (a
rejection on an existing channel quotes its snapshot price). Registration bodies are buyer-signed
(kasgate-channel-open-v1, `tests.channel_open_support`).
"""

import asyncio
import base64
import hashlib
import json
import random
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
from app.bip340 import public_key_from_secret, sign_schnorr
from app.channel_gateway import (
    SqlChannelStore,
    _contract_min_closable_settled_sompi,
    min_closable_settled_sompi,
    vault_closable,
)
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
from app.channels.voucher import MAX_FEE_BASE_SOMPI, MAX_SCRIPT_INT, ChannelNetwork, VoucherError, voucher_digest
from app.models import Channel, ChannelStatus, Endpoint, WebhookEvent
from app.schemas import HEADER_CHANNEL_VOUCHER
from tests.channel_open_support import open_digest, signed
from tests.conftest import PRICE_SOMPI, Seed, StubEngine, Upstream
from tests.test_api import bearer, endpoint_payload
from tests.test_channel_gateway import (
    BUYER,
    BUYER_SECRET,
    CAPACITY,
    COVENANT,
    OPEN_DAA,
    OTHER_SECRET,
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
CHEAP = 10_000_000  # 0.1 KAS: below the 0.4 KAS floor; only reachable by a row written before ruling 3 (or by SQL)
CONTRACT_MIN = 40_000_000  # 0.4 KAS: the smallest settled amount channel.sil can close (0.2 KAS fee + 0.2 KAS out)
FLOOR = 41_000_000  # 0.41 KAS: the minimum vault close (fee schedule v2), ruling 3's smallest channel_price_sompi
COVENANT_ID = "cd" * 32  # covenant id the faked chain reports for FUNDING_TXID:0


def raw_header(payload: dict[str, Any]) -> dict[str, str]:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return {HEADER_CHANNEL_VOUCHER: base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")}


async def set_channel_price(maker: async_sessionmaker[AsyncSession], slug: str, price: int | None) -> None:
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == slug).values(channel_price_sompi=price))
        await session.commit()


def covenant_close_fee(settled: int, fee_per_mille: int = 10) -> int:
    """channel.sil, literally: pct = (settled * 10 + 999) / 1000 (integer division), fee = max(pct, FEE_FLOOR).
    `fee_per_mille=15` is the earlier 1.5 % covenant (channel_v1_150bps.sil)."""
    pct = (settled * fee_per_mille + 999) // 1000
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
    for settled in (500_000_000, 500_000_001, MAX_FEE_BASE_SOMPI):
        voucher = VoucherIn(covenant_id=COVENANT, sequence=1, settled_sompi=settled, sig=sign(COVENANT, 1, settled))
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snap, voucher, settled, OPEN_DAA)
        assert err.value.code == "over_capacity"
    with pytest.raises(ValidationError):  # above MAX_FEE_BASE the voucher model itself refuses it (channel.sil guard)
        VoucherIn(covenant_id=COVENANT, sequence=1, settled_sompi=MAX_FEE_BASE_SOMPI + 1, sig="00" * 64)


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


async def test_rt_vouchers_after_an_onchain_close_are_refused_before_the_watcher_pass(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    """Finding 5 (fixed): the voucher path checks the funding outpoint in the node's UTXO index, so a voucher sent
    after the merchant's close tx is accepted is refused even before the 60 s watcher runs, and channel.closed then
    reports the last_settled the close actually paid."""
    await _channel_webhook(sessionmaker, seeded.merchant_id, ["channel.closed", "channel.refunded"])
    await insert_channel(sessionmaker, seeded, last_sequence=2, last_settled=2 * PRICE_SOMPI)
    row = await channel_row(sessionmaker)
    # The merchant closes on chain with voucher 2 here; the watcher has not run yet.
    stub_engine.spent_channel_outpoints.add((row.funding_tx_id, row.output_index))
    before = len(upstream.requests)
    late = await client.get("/p/weather", headers=voucher_header(3, 3 * PRICE_SOMPI))
    assert late.status_code == 402
    assert late.json()["reason"] == "channel_not_open"
    assert late.json()["accepts"][0]["price_sompi"] == PRICE_SOMPI
    assert len(upstream.requests) == before
    assert stub_engine.channel_funding_checks[-1] == (row.script_public_key, row.funding_tx_id, row.output_index)
    assert (await channel_row(sessionmaker)).last_sequence == 2
    assert await SqlChannelStore(sessionmaker).mark_channel_spent(COVENANT, "closed", "c1" * 32)
    async with sessionmaker() as session:
        event = (
            await session.execute(select(WebhookEvent).where(WebhookEvent.event_type == "channel.closed"))
        ).scalar_one()
    assert event.payload["data"]["last_settled_sompi"] == 2 * PRICE_SOMPI


async def test_rt_funding_check_node_failure_fails_closed_and_records_nothing(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    """Finding 5: a node failure during the funding check is 503 rpc_unavailable; the voucher is not recorded, nothing
    is forwarded, and the same voucher is accepted once the node answers again."""
    from app.payments import RpcUnavailableError

    await insert_channel(sessionmaker, seeded)
    stub_engine.channel_funding_error = RpcUnavailableError("node down")
    before = len(upstream.requests)
    down = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert (down.status_code, down.json()["error"]) == (503, "rpc_unavailable")
    assert len(upstream.requests) == before
    assert (await channel_row(sessionmaker)).last_sequence == 0
    stub_engine.channel_funding_error = None
    assert (await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))).status_code == 200
    assert len(upstream.requests) == before + 1


async def test_rt_unknown_channel_is_refused_without_a_node_call(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
    stub_engine: StubEngine,
) -> None:
    response = await client.get("/p/weather", headers=voucher_header(1, PRICE_SOMPI))
    assert response.json()["reason"] == "channel_not_found"
    assert stub_engine.channel_funding_checks == []


def test_rt_close_below_min_closable_is_refused_and_threshold_is_exact() -> None:
    assert _contract_min_closable_settled_sompi() == CONTRACT_MIN
    for settled in (1, CHEAP, CONTRACT_MIN - 1):
        assert not closable(settled)
        with pytest.raises(VoucherError) as err:
            close_figures(settled)
        assert err.value.code == "close_infeasible"
    figures = close_figures(CONTRACT_MIN)
    assert (figures.merchant_output_sompi, figures.treasury_output_sompi) == (MIN_OUT, MIN_OUT)
    threshold = min_closable_settled_sompi()  # gateway policy: the 0.41 KAS minimum vault close
    assert threshold == FLOOR
    assert not vault_closable(threshold - 1)
    assert vault_closable(threshold)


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
    samples += [1_999_999_999, 2_000_000_000, 2_000_000_001, 2_000_000_100, 2_000_000_101]
    samples += [rng.randrange(1, 10**15) for _ in range(5000)]
    for settled in samples:
        assert close_fee(settled) == covenant_close_fee(settled), settled
        assert close_fee(settled, 150) == covenant_close_fee(settled, 15), settled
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
    """The covenant computes settled * 15 + 999 in signed 64-bit script numbers, which overflows above this settled
    amount (~6.15e9 KAS). Wave 3 closed the gap: channel.sil requires settled <= MAX_FEE_BASE and the gateway helpers
    refuse anything above the same bound instead of computing a fee the script could never pay."""
    bound = (MAX_SCRIPT_INT - 999) // 15
    assert bound == MAX_FEE_BASE_SOMPI == 614_891_469_123_651_653
    assert close_fee(bound) == covenant_close_fee(bound)
    assert close_fee(bound, 150) == covenant_close_fee(bound, 15)
    with pytest.raises(VoucherError) as err:
        close_fee(bound + 1)  # Python has no overflow; the script would, so the helper refuses
    assert err.value.code == "out_of_range"


# ================================================================ 5. the sub-0.6 KAS channel price


async def test_rt_sub_threshold_increment_serves_calls_that_cannot_be_closed(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    upstream: Upstream,
) -> None:
    """Why ruling 3 exists. With channel_price_sompi < 0.4 KAS a buyer can take ceil(0.4 KAS / increment) - 1 calls per
    channel, stop, and refund the whole capacity after the timeout: the merchant cannot broadcast any close for them.
    0.1 KAS -> 3 uncollectable calls; 1 sompi -> 39_999_999. The API now refuses such an increment (see
    test_rt_channel_price_floor_*); this row is written directly, as a channel opened before the floor would be."""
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
    assert -(-_contract_min_closable_settled_sompi() // CHEAP) - 1 == 3
    assert -(-_contract_min_closable_settled_sompi() // 1) - 1 == 39_999_999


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
    # Finding 6 (fixed): the rejection's accepts entry quotes this channel's snapshot increment, not the endpoint's
    # current one for new channels; the message carries the exact expected settled amount.
    assert wrong.json()["accepts"][0]["price_sompi"] == CHEAP
    assert wrong.json()["accepts"][0]["params_url"] == f"/v1/channels/params?slug={seeded.slug}"
    assert str(2 * CHEAP) in wrong.json()["message"]
    await set_channel_price(sessionmaker, seeded.slug, None)
    assert (await client.get("/p/weather", headers=voucher_header(2, 2 * CHEAP))).status_code == 200


# ---------------------------------------------------------------- finding L and ruling 3: channel_price_sompi writes


@pytest.mark.parametrize("value", [str(FLOOR), float(FLOOR), True, "1000000", 1000000.0], ids=lambda v: repr(v))
async def test_rt_l_channel_price_write_rejects_non_int_json(
    client: httpx.AsyncClient, seeded: Seed, value: object
) -> None:
    """Finding L (fixed): channel_price_sompi is a strict JSON integer on update and on create (no numeric string,
    float or bool coercion)."""
    response = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"channel_price_sompi": value}, headers=bearer(seeded)
    )
    assert response.status_code == 422, (
        f"{value!r} -> {response.status_code} {response.json().get('channel_price_sompi')}"
    )
    created = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="rt-strict", channel_price_sompi=value), headers=bearer(seeded)
    )
    assert created.status_code == 422, created.text


@pytest.mark.parametrize("value", [1, CHEAP, FLOOR - 1], ids=["one-sompi", "0.1-kas", "floor-minus-one"])
async def test_rt_channel_price_floor_is_enforced_on_create_and_update(
    client: httpx.AsyncClient, seeded: Seed, value: int
) -> None:
    """Ruling 3: channel_price_sompi >= 41_000_000 (0.41 KAS, the minimum vault close), 422 below it."""
    assert min_closable_settled_sompi() == FLOOR
    patched = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"channel_price_sompi": value}, headers=bearer(seeded)
    )
    assert patched.status_code == 422, patched.text
    assert "at least 41000000 sompi" in patched.text
    created = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="rt-floor", channel_price_sompi=value), headers=bearer(seeded)
    )
    assert created.status_code == 422, created.text
    assert "at least 41000000 sompi" in created.text


async def test_rt_channel_price_at_the_floor_is_accepted_and_its_first_voucher_is_closable(
    client: httpx.AsyncClient, seeded: Seed
) -> None:
    patched = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}", json={"channel_price_sompi": FLOOR}, headers=bearer(seeded)
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["channel_price_sompi"] == FLOOR
    created = await client.post(
        "/v1/endpoints", json=endpoint_payload(slug="rt-floor-ok", channel_price_sompi=FLOOR), headers=bearer(seeded)
    )
    assert created.status_code == 201, created.text
    assert closable(FLOOR)
    assert vault_closable(FLOOR)


# ---------------------------------------------------------------- finding M1: signed registration


async def test_rt_m1_third_party_cannot_register_a_funded_channel_under_another_slug(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding M1 (fixed): POST /v1/channels needs the buyer's signature over the slug and the funding outpoint. A
    squatter without the buyer's key gets 422 channel_open_signature_invalid whatever it sends: no signature, the
    buyer's own signature (for "weather") relabelled to another slug, or its own key's signature."""
    await _second_channel_endpoint(client, seeded, "rt-other", FLOOR)
    a = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(a, CAPACITY))
    buyers = _signed_open("weather")
    attempts = [
        _open_body("rt-other"),
        {**_open_body("rt-other"), "buyer_sig": buyers["buyer_sig"]},
        signed(_open_body("rt-other"), OTHER_SECRET),
    ]
    for squat in attempts:
        squatter = await client.post("/v1/channels", json=squat)
        assert (squatter.status_code, squatter.json()["error"]) == (422, "channel_open_signature_invalid")
    assert await _channel_count(sessionmaker) == 0

    buyer = await client.post("/v1/channels", json=buyers)
    assert buyer.status_code == 201, buyer.text
    assert buyer.json() == {"channel_id": COVENANT_ID, "slug": "weather", "price_sompi": a.price_sompi}
    paid = await client.get("/p/weather", headers=voucher_header(1, a.price_sompi, covenant=COVENANT_ID))
    assert paid.status_code == 200, paid.text
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT_ID))).scalar_one()
    assert (row.slug, row.price_sompi) == ("weather", a.price_sompi)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.pop("buyer_sig"),
        lambda b: b.update(buyer_sig=None),
        lambda b: b.update(buyer_sig=""),
        lambda b: b.update(buyer_sig=b["buyer_sig"].upper()),
        lambda b: b.update(buyer_sig=b["buyer_sig"][:-2]),
        lambda b: b.update(buyer_sig=b["buyer_sig"] + "00"),
        lambda b: b.update(buyer_sig="zz" + b["buyer_sig"][2:]),
        lambda b: b.update(buyer_sig="00" * 64),
        lambda b: b.update(buyer_sig=b["buyer_sig"][:-1] + ("0" if b["buyer_sig"][-1] != "0" else "1")),
        lambda b: b.update(capacity_sompi=b["capacity_sompi"] + 1),
        lambda b: b.update(output_index=1),
        lambda b: b.update(funding_txid="ef" * 32),
        lambda b: b.update(merchant_pubkey="11" * 32),
    ],
    ids=[
        "missing",
        "null",
        "empty",
        "uppercase",
        "short",
        "long",
        "non-hex",
        "zero",
        "one-nibble",
        "capacity-changed",
        "output-index-changed",
        "txid-changed",
        "merchant-pubkey-added",
    ],
)
async def test_rt_missing_malformed_or_non_matching_buyer_sig_is_422_before_any_chain_lookup(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mutate: Any,
) -> None:
    called: list[Any] = []

    async def no_chain(*args: Any, **kwargs: Any) -> VerifiedOpen:
        called.append(args)
        raise AssertionError("verify_open must not run without a valid buyer_sig")

    monkeypatch.setattr(channel_gateway, "verify_open", no_chain)
    body = _signed_open("weather")
    mutate(body)
    response = await client.post("/v1/channels", json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "channel_open_signature_invalid"
    assert called == []
    assert await _channel_count(sessionmaker) == 0


@pytest.mark.parametrize("value", [12, ["ab"], {"sig": "ab"}], ids=["int", "list", "object"])
async def test_rt_non_string_buyer_sig_is_a_422_validation_error(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,
    value: object,  # noqa: F811
) -> None:
    """A buyer_sig that is not a JSON string never reaches the route: FastAPI's 422 (strict body)."""
    response = await client.post("/v1/channels", json={**_open_body("weather"), "buyer_sig": value})
    assert response.status_code == 422


async def test_rt_a_voucher_signature_cannot_be_used_as_a_registration_signature(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    body = {**_open_body("weather"), "buyer_sig": sign(COVENANT, 1, PRICE_SOMPI)}
    response = await client.post("/v1/channels", json=body)
    assert (response.status_code, response.json()["error"]) == (422, "channel_open_signature_invalid")


async def test_rt_static_merchant_pubkey_is_signed_as_sent(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On an ordinary endpoint merchant_pubkey may be sent (it must be the static key) and is then the signed 8th
    line; a signature over the empty 8th line does not cover a request that carries the key, and vice versa."""
    a = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(a, CAPACITY))
    unsigned_key = {**_signed_open("weather"), "merchant_pubkey": a.merchant_pubkey}
    response = await client.post("/v1/channels", json=unsigned_key)
    assert (response.status_code, response.json()["error"]) == (422, "channel_open_signature_invalid")
    wrong_key = signed({**_open_body("weather"), "merchant_pubkey": "22" * 32}, BUYER_SECRET)
    response = await client.post("/v1/channels", json=wrong_key)
    assert (response.status_code, response.json()["error"]) == (422, "merchant_pubkey_mismatch")
    with_key = signed({**_open_body("weather"), "merchant_pubkey": a.merchant_pubkey}, BUYER_SECRET)
    response = await client.post("/v1/channels", json=with_key)
    assert response.status_code == 201, response.text
    assert response.json()["slug"] == "weather"


# ---------------------------------------------------------------- finding M2: price echo and expected price


async def test_rt_m2_price_change_between_params_and_open_is_detectable_by_the_buyer(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding M2 (fixed): a buyer that pins expected_price_sompi gets 422 price_mismatch before anything is
    recorded; one that does not sees the snapshotted price in the 201."""
    await set_channel_price(sessionmaker, seeded.slug, FLOOR)
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    assert seen.price_sompi == FLOOR
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(seen, CAPACITY))
    await set_channel_price(sessionmaker, seeded.slug, 2 * FLOOR)  # merchant edit while the funding tx confirms

    pinned = await client.post("/v1/channels", json=_signed_open("weather", expected_price_sompi=seen.price_sompi))
    assert pinned.status_code == 422, pinned.text
    assert pinned.json()["error"] == "price_mismatch"
    assert str(seen.price_sompi) in pinned.json()["message"] and str(2 * FLOOR) in pinned.json()["message"]
    assert await _channel_count(sessionmaker) == 0

    opened = await client.post("/v1/channels", json=_signed_open("weather"))
    assert opened.status_code == 201, opened.text
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT_ID))).scalar_one()
    assert opened.json() == {"channel_id": COVENANT_ID, "slug": "weather", "price_sompi": row.price_sompi}
    assert row.price_sompi == 2 * FLOOR != seen.price_sompi


async def test_rt_matching_expected_price_is_recorded(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(seen, CAPACITY))
    opened = await client.post("/v1/channels", json=_signed_open("weather", expected_price_sompi=seen.price_sompi))
    assert opened.status_code == 201, opened.text
    assert opened.json()["price_sompi"] == seen.price_sompi


@pytest.mark.parametrize("value", [str(PRICE_SOMPI), float(PRICE_SOMPI), True, 0, -1, 2**63], ids=lambda v: repr(v))
async def test_rt_expected_price_is_a_strict_positive_integer(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    value: object,
) -> None:
    response = await client.post("/v1/channels", json=_signed_open("weather", expected_price_sompi=value))
    assert response.status_code == 422, response.text
    assert await _channel_count(sessionmaker) == 0


async def test_rt_409_channel_exists_reports_only_the_recorded_slug_and_price(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeat registration (SDK recovery) is 409 with the recorded slug and snapshot price, even after the
    endpoint's price changed, so the SDK can tell its own registration apart; a repeat with a bad signature is
    still 422."""
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(seen, CAPACITY))
    assert (await client.post("/v1/channels", json=_signed_open("weather"))).status_code == 201
    await set_channel_price(sessionmaker, seeded.slug, FLOOR)
    again = await client.post("/v1/channels", json=_signed_open("weather", expected_price_sompi=seen.price_sompi))
    assert again.status_code == 409, again.text
    assert again.json() == {
        "error": "channel_exists",
        "message": "this channel is already recorded",
        "slug": "weather",
        "price_sompi": seen.price_sompi,
    }
    unsigned = await client.post("/v1/channels", json=_open_body("weather"))
    assert (unsigned.status_code, unsigned.json()["error"]) == (422, "channel_open_signature_invalid")
    assert await _channel_count(sessionmaker) == 1


async def test_rt_409_from_a_concurrent_insert_race_also_reports_slug_and_price(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row appears between the pre-check and the insert (a parallel registration): the unique index fires and
    the 409 still carries the recorded slug and price."""
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    real = channel_opening.verify_open
    node = _chain_with_buyer_funding(seen, CAPACITY)

    async def racing_verify(_node: Any, _lookup: Any, params: ChannelParamsOut, body: Any) -> VerifiedOpen:
        verified = await real(node, FakeLookup(), params, body, wait_seconds=0.0, sleep=_nosleep)
        async with sessionmaker() as session:
            session.add(
                Channel(
                    covenant_id=verified.covenant_id,
                    slug=seeded.slug,
                    merchant_id=seeded.merchant_id,
                    buyer_pubkey=body.buyer_pubkey,
                    capacity_sompi=verified.capacity_sompi,
                    funding_tx_id=body.funding_txid,
                    output_index=body.output_index,
                    open_daa=verified.open_daa,
                    timeout_daa=params.timeout_daa,
                    script_public_key=verified.script_public_key,
                    merchant_pubkey=verified.merchant_pubkey,
                    price_sompi=params.price_sompi,
                    status=ChannelStatus.OPEN,
                )
            )
            await session.commit()
        return verified

    monkeypatch.setattr(channel_gateway, "verify_open", racing_verify)
    raced = await client.post("/v1/channels", json=_signed_open("weather"))
    assert raced.status_code == 409, raced.text
    assert raced.json() == {
        "error": "channel_exists",
        "message": "this channel is already recorded",
        "slug": "weather",
        "price_sompi": seen.price_sompi,
    }
    assert await _channel_count(sessionmaker) == 1


PLAIN_409: dict[str, Any] = {"error": "channel_exists", "message": "this channel is already recorded"}


def _stranger_probe(slug: str) -> dict[str, Any]:
    """A validly signed registration of the same funding outpoint by ANOTHER key (the stranger's), with capacity 1."""
    body = {**_open_body(slug, capacity=1), "buyer_pubkey": public_key_from_secret(OTHER_SECRET).hex()}
    return signed(body, OTHER_SECRET)


async def test_rt_409_probe_by_another_buyer_key_does_not_disclose_slug_or_price(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """05 QA M1: the 409 slug/price echo is only for the recorded channel's own buyer. A stranger who signs a probe
    with their own key, under another slug and with capacity 1, gets the plain 409 (pre-insert lookup)."""
    await _second_channel_endpoint(client, seeded, "rt-probe", FLOOR)
    seen = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    _use_fake_chain(monkeypatch, _chain_with_buyer_funding(seen, CAPACITY))
    assert (await client.post("/v1/channels", json=_signed_open("weather"))).status_code == 201

    for slug in ("weather", "rt-probe"):
        probe = await client.post("/v1/channels", json=_stranger_probe(slug))
        assert probe.status_code == 409, probe.text
        assert probe.json() == PLAIN_409, probe.json()
        assert "weather" not in probe.text and str(seen.price_sompi) not in probe.text
    # a stranger's probe with a bad signature is still 422, not a 409
    bad = {**_stranger_probe("rt-probe"), "buyer_sig": "00" * 64}
    assert (await client.post("/v1/channels", json=bad)).status_code == 422

    own = await client.post("/v1/channels", json=_signed_open("weather"))
    assert own.status_code == 409
    assert own.json() == {**PLAIN_409, "slug": "weather", "price_sompi": seen.price_sompi}
    assert await _channel_count(sessionmaker) == 1


async def test_rt_409_from_an_insert_race_does_not_disclose_slug_or_price_to_another_buyer_key(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """05 QA M1, insert-race path: the buyer's row appears between the stranger's pre-check and insert; the
    IntegrityError 409 is plain for the stranger."""
    assert (await client.get("/v1/channels/params?slug=weather")).status_code == 200

    async def racing_verify(_node: Any, _lookup: Any, params: ChannelParamsOut, body: Any) -> VerifiedOpen:
        async with sessionmaker() as session:
            session.add(
                Channel(
                    covenant_id=COVENANT_ID,
                    slug=seeded.slug,
                    merchant_id=seeded.merchant_id,
                    buyer_pubkey=BUYER,
                    capacity_sompi=CAPACITY,
                    funding_tx_id=body.funding_txid,
                    output_index=body.output_index,
                    open_daa=OPEN_DAA,
                    timeout_daa=params.timeout_daa,
                    script_public_key="0000aa20" + "11" * 32 + "87",
                    merchant_pubkey=params.merchant_pubkey,
                    price_sompi=params.price_sompi,
                    status=ChannelStatus.OPEN,
                )
            )
            await session.commit()
        return VerifiedOpen(
            covenant_id="cf" * 32,
            open_daa=OPEN_DAA,
            capacity_sompi=CAPACITY,
            script_public_key="0000aa20" + "22" * 32 + "87",
            merchant_pubkey=params.merchant_pubkey,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", racing_verify)
    probe = await client.post("/v1/channels", json=_stranger_probe("weather"))
    assert probe.status_code == 409, probe.text
    assert probe.json() == PLAIN_409, probe.json()
    assert await _channel_count(sessionmaker) == 1


# ---------------------------------------------------------------- kasgate-channel-open-v1 vectors (PR #83, b8b99847)

VECTORS_PATH = Path(__file__).parent / "fixtures" / "channel_open_v1.json"
SDK_VECTORS_PATH = Path(__file__).parents[3] / "packages" / "buyer-sdk" / "tests" / "vectors" / "channel_open_v1.json"
VECTORS: dict[str, Any] = json.loads(VECTORS_PATH.read_text())


def test_rt_vector_file_is_the_sdk_file_byte_for_byte() -> None:
    """A copy of PR #83's packages/buyer-sdk/tests/vectors/channel_open_v1.json (sha256 4ec97367...); once both PRs
    are on main the two files must stay identical."""
    assert hashlib.sha256(VECTORS_PATH.read_bytes()).hexdigest() == (
        "4ec973673a9e0b0e6ef65e8a81e9c65a3b8c29e751d9625dfab8205ad64447d9"
    )
    if SDK_VECTORS_PATH.exists():
        assert SDK_VECTORS_PATH.read_bytes() == VECTORS_PATH.read_bytes()


def test_rt_vector_constants_match_the_gateway() -> None:
    assert VECTORS["tag"] == channel_gateway.OPEN_TAG
    assert VECTORS["domain_line"] == channel_gateway.OPEN_DOMAIN
    assert VECTORS["network_line"] == channel_gateway.channel_open_network() == "testnet-10"
    assert VECTORS["tag_hash"] == hashlib.sha256(channel_gateway.OPEN_TAG.encode()).hexdigest()
    assert VECTORS["buyer_pubkey"] == public_key_from_secret(bytes.fromhex(VECTORS["buyer_private_key"])).hex()
    assert len(VECTORS["cases"]) == 3


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]])
def test_rt_gateway_matches_the_sdk_vectors_byte_for_byte(case: dict[str, Any]) -> None:
    fields = case["request_fields"]
    message = channel_gateway.channel_open_message(
        network=VECTORS["network_line"],
        slug=fields["slug"],
        funding_txid=fields["funding_txid"],
        output_index=fields["output_index"],
        buyer_pubkey=fields["buyer_pubkey"],
        capacity_sompi=fields["capacity_sompi"],
        merchant_pubkey=fields.get("merchant_pubkey"),
    )
    assert message.hex() == case["message_hex"]
    assert message.decode() == case["message_utf8"]
    digest = channel_gateway.channel_open_digest(
        network=VECTORS["network_line"],
        slug=fields["slug"],
        funding_txid=fields["funding_txid"],
        output_index=fields["output_index"],
        buyer_pubkey=fields["buyer_pubkey"],
        capacity_sompi=fields["capacity_sompi"],
        merchant_pubkey=fields.get("merchant_pubkey"),
    )
    assert digest.hex() == case["digest"]
    secret = bytes.fromhex(VECTORS["buyer_private_key"])
    assert sign_schnorr(digest, secret, bytes.fromhex(VECTORS["aux_rand"])).hex() == case["signature"]
    body = channel_gateway.ChannelOpenRequest.model_validate({**fields, "buyer_sig": case["signature"]})
    assert channel_gateway.open_signature_valid(body)
    # the test helper (an independent implementation) agrees too
    assert open_digest(fields).hex() == case["digest"]
    if "merchant_pubkey" in fields:
        dropped = {k: v for k, v in fields.items() if k != "merchant_pubkey"}
        unbound = channel_gateway.ChannelOpenRequest.model_validate({**dropped, "buyer_sig": case["signature"]})
    else:
        added = {**fields, "merchant_pubkey": VECTORS["merchant_pubkey"]}
        unbound = channel_gateway.ChannelOpenRequest.model_validate({**added, "buyer_sig": case["signature"]})
    assert not channel_gateway.open_signature_valid(unbound)


async def test_rt_gateway_accepts_a_vector_signature_end_to_end(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route accepts the SDK's vector signature (case 3: slug, outpoint and capacity as in the vector)."""
    case = VECTORS["cases"][2]
    fields = case["request_fields"]
    await _second_channel_endpoint(client, seeded, fields["slug"], FLOOR)

    async def fake_open(_node: Any, _lookup: Any, params: ChannelParamsOut, body: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id="ce" * 32,
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=params.merchant_pubkey,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_open)
    response = await client.post("/v1/channels", json={**fields, "buyer_sig": case["signature"]})
    assert response.status_code == 201, response.text
    assert response.json() == {"channel_id": "ce" * 32, "slug": fields["slug"], "price_sompi": FLOOR}


# ---------------------------------------------------------------- finding 5: the engine's funding check


async def test_rt_engine_funding_check_reads_the_covenant_address_once() -> None:
    from app.channels.covenant import p2sh_script_public_key
    from app.config import get_settings
    from app.kaspa_engine import KaspaEngine

    spk_hex = p2sh_script_public_key(b"\x51").hex()
    entry = utxo_entry(spk_hex)
    node = FakeNode(responses=[[entry]])
    engine = KaspaEngine(get_settings())
    engine.utxos_for_address = node.utxos_for_address  # type: ignore[method-assign]
    assert await engine.channel_funding_unspent(spk_hex, FUNDING_TXID, 0) is True
    node.responses = [[]]
    assert await engine.channel_funding_unspent(spk_hex, FUNDING_TXID, 0) is False
    node.responses = [[entry]]
    assert await engine.channel_funding_unspent(spk_hex, FUNDING_TXID, 1) is False
    assert len(node.calls) == 3 and len(set(node.calls)) == 1
    assert node.calls[0] == channel_address_of(spk_hex)
    with pytest.raises(ValueError):
        await engine.channel_funding_unspent("00", FUNDING_TXID, 0)


def channel_address_of(spk_hex: str) -> str:
    from kaspa import ScriptPublicKey, address_from_script_public_key

    raw = bytes.fromhex(spk_hex)
    script = ScriptPublicKey(int.from_bytes(raw[:2], "big"), raw[2:])  # type: ignore[arg-type]
    return str(address_from_script_public_key(script, "testnet").to_string())


# ================================================================ former holes (fixed) and their helpers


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
    """The unsigned fields of a registration (what the buyer signs)."""
    return {
        "slug": slug,
        "funding_txid": FUNDING_TXID,
        "output_index": 0,
        "buyer_pubkey": BUYER,
        "capacity_sompi": capacity,
    }


def _signed_open(slug: str, **extra: Any) -> dict[str, Any]:
    return signed(_open_body(slug), BUYER_SECRET, **extra)


async def _channel_count(maker: async_sessionmaker[AsyncSession]) -> int:
    async with maker() as session:
        return int((await session.execute(select(func.count()).select_from(Channel))).scalar_one())


async def test_rt_channel_script_does_not_bind_the_slug_or_the_price(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
) -> None:
    """Root cause of finding M1: two endpoints of one merchant compile the byte-identical covenant, so only the
    buyer's registration signature (which covers the slug) binds a funded channel to one slug."""
    await _second_channel_endpoint(client, seeded, "rt-other", FLOOR)
    a = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=weather")).json())
    b = ChannelParamsOut.model_validate((await client.get("/v1/channels/params?slug=rt-other")).json())
    assert a.price_sompi != b.price_sompi
    assert expected_script_public_key(a, bytes.fromhex(BUYER)) == expected_script_public_key(b, bytes.fromhex(BUYER))
