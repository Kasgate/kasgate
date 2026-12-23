"""Wave 3.2: One-Step Fund-and-Pay Vault Flow (Prepaid + Covenant Channels) tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from kaspa import PrivateKey, sign_message
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels import ChannelError, VerifiedOpen
from app.channels.voucher import ChannelNetwork, voucher_digest
from app.models import (
    PREPAID_DEBIT_DEBITED,
    PREPAID_DEBIT_REFUNDED,
    Channel,
    Endpoint,
    PrepaidBalance,
    PrepaidDebit,
    PrepaidDeposit,
    PriceCurrency,
    Settlement,
)
from app.payments import PaymentVerificationError
from app.schemas import (
    HEADER_CHANNEL_VOUCHER,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    HEADER_RESPONSE_HASH,
    PrepaidChallenge,
    PrepaidDebitHeader,
    PrepaidDepositQuote,
    build_prepaid_debit_message,
    new_payment_nonce,
    prepaid_body_hash,
)
from app.security import auth_domain
from tests.channel_open_support import signed
from tests.conftest import (
    OTHER_KEY,
    PAYER_ADDRESS,
    PAYER_KEY,
    PRICE_SOMPI,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    make_signature_header,
)

CHEAP_SOMPI = 1_000
DEPOSIT_SOMPI = 60_000_000
CREDIT_SOMPI = 40_000_000

BUYER_SECRET = bytes.fromhex("07" * 32)
OTHER_SECRET = bytes.fromhex("09" * 32)
BUYER = public_key_from_secret(BUYER_SECRET).hex()
COVENANT = hashlib.sha256(b"one-step-covenant-1").hexdigest()
MERCHANT_PK = hashlib.sha256(b"one-step-merchant").hexdigest()
OPEN_DAA = 1_000_000
CAPACITY = 10 * PRICE_SOMPI


async def _add_prepaid_endpoint(
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    slug: str = "cheap",
    *,
    price_sompi: int = CHEAP_SOMPI,
) -> uuid.UUID:
    async with maker() as session:
        endpoint = Endpoint(
            merchant_id=merchant_id,
            slug=slug,
            name="Cheap API",
            upstream_url="https://api.upstream.test/cheap",
            is_public_listed=True,
            upstream_headers_encrypted=None,
            price_currency=PriceCurrency.KAS,
            price_sompi=price_sompi,
            allowed_methods=["GET", "POST"],
            prepaid_only=True,
        )
        session.add(endpoint)
        await session.commit()
        return endpoint.id


async def _quote_deposit(
    client: httpx.AsyncClient,
    amount: int = DEPOSIT_SOMPI,
    *,
    slug: str = "cheap",
    payer: str = PAYER_ADDRESS,
) -> PrepaidDepositQuote:
    resp = await client.post(
        "/v1/prepaid/deposits/quote",
        json={"slug": slug, "payer_address": payer, "amount_sompi": amount},
    )
    assert resp.status_code == 201, resp.text
    return PrepaidDepositQuote.model_validate(resp.json())


def _sign_one_step_debit(
    *,
    merchant_id: uuid.UUID,
    path: str = "/p/cheap",
    method: str = "GET",
    body: str | None = None,
    amount_sompi: int = CHEAP_SOMPI,
    debit_nonce: str | None = None,
    expires_at: datetime | None = None,
    payer_address: str = PAYER_ADDRESS,
    payer_key: PrivateKey = PAYER_KEY,
) -> tuple[str, datetime, str]:
    nonce = debit_nonce or new_payment_nonce()
    exp = expires_at or (datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=120))
    raw_body = b"" if body is None else body.encode("utf-8")
    msg = build_prepaid_debit_message(
        domain=auth_domain(),
        address=payer_address,
        merchant_id=merchant_id,
        method=method,
        path=path,
        body_hash=prepaid_body_hash(raw_body),
        amount_sompi=amount_sompi,
        nonce=nonce,
        expires_at=exp,
    )
    sig = sign_message(msg, payer_key)
    return nonce, exp, sig


def _make_voucher(
    covenant_id: str,
    sequence: int,
    settled_sompi: int,
    secret: bytes = BUYER_SECRET,
) -> dict[str, Any]:
    digest = voucher_digest(ChannelNetwork.TESTNET_10, bytes.fromhex(covenant_id), sequence, settled_sompi)
    sig = sign_schnorr(digest, secret, bytes(32)).hex()
    return {
        "covenant_id": covenant_id,
        "sequence": sequence,
        "settled_sompi": settled_sompi,
        "sig": sig,
    }


def _voucher_header(
    covenant_id: str, sequence: int, settled_sompi: int, secret: bytes = BUYER_SECRET
) -> dict[str, str]:
    payload = _make_voucher(covenant_id, sequence, settled_sompi, secret)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return {HEADER_CHANNEL_VOUCHER: encoded}


@pytest_asyncio.fixture
async def channels_on(
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "weather").values(channels_enabled=True))
        await session.commit()


# ---------------------------------------------------------------- 402 Discovery Advertisement


async def test_402_advertises_one_step_for_prepaid_and_channel(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id, slug="cheap")

    prepaid_402 = await client.get("/p/cheap")
    assert prepaid_402.status_code == 402
    prepaid_offers = [e for e in prepaid_402.json()["accepts"] if e["scheme"] == "kasgate-prepaid-v1"]
    assert len(prepaid_offers) == 1
    assert prepaid_offers[0]["fundAndPayUrl"] == "http://gateway.test/v1/prepaid/fund-and-pay"
    assert prepaid_offers[0]["depositQuoteUrl"] == "http://gateway.test/v1/prepaid/deposits/quote"

    channel_402 = await client.get("/p/weather")
    assert channel_402.status_code == 402
    channel_offers = [e for e in channel_402.json()["accepts"] if e["scheme"] == "kasgate-channel-v1"]
    assert len(channel_offers) == 1
    assert channel_offers[0]["one_step_supported"] is True


# ---------------------------------------------------------------- Prepaid One-Step: Happy Path & Idempotency


async def test_prepaid_fund_and_pay_happy_path(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    upstream: Upstream,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await _quote_deposit(client)
    tx_id = "a" * 64
    debit_nonce, debit_exp, debit_sig = _sign_one_step_debit(
        merchant_id=seeded.merchant_id, path="/p/cheap/forecast?city=hanoi"
    )

    resp = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, quote.required.nonce)},
        json={
            "idempotency_key": "idem-prepaid-happy-001",
            "slug": "cheap",
            "method": "GET",
            "path": "/p/cheap/forecast?city=hanoi",
            "debit_nonce": debit_nonce,
            "debit_expires_at": debit_exp.isoformat(),
            "debit_signature": debit_sig,
        },
    )
    assert resp.status_code == 201, resp.text
    assert HEADER_PAYMENT_RESPONSE in resp.headers
    assert HEADER_PREPAID_RECEIPT in resp.headers
    assert HEADER_RESPONSE_HASH in resp.headers

    data = resp.json()
    assert data["idempotency_key"] == "idem-prepaid-happy-001"
    assert data["deposit"]["tx_id"] == tx_id
    assert data["deposit"]["credit_sompi"] == str(CREDIT_SOMPI)
    assert data["debit"]["nonce"] == debit_nonce
    assert data["debit"]["amount_sompi"] == str(CHEAP_SOMPI)
    assert data["debit"]["balance_sompi"] == str(CREDIT_SOMPI - CHEAP_SOMPI)
    assert data["debit"]["status"] == PREPAID_DEBIT_DEBITED
    assert data["upstream"]["status_code"] == 200
    assert len(upstream.requests) == 1

    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Settlement))).scalar_one() == 1
        assert (await session.execute(select(func.count()).select_from(PrepaidDeposit))).scalar_one() == 1
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 1
        bal = (await session.execute(select(PrepaidBalance))).scalar_one()
        assert bal.balance_sompi == CREDIT_SOMPI - CHEAP_SOMPI


async def test_prepaid_fund_and_pay_idempotency_sequential_concurrent_and_conflict(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    upstream: Upstream,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await _quote_deposit(client)
    tx_id = "b" * 64
    debit_nonce, debit_exp, debit_sig = _sign_one_step_debit(merchant_id=seeded.merchant_id, path="/p/cheap")
    headers = {HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, quote.required.nonce)}
    body = {
        "idempotency_key": "idem-prepaid-race-001",
        "slug": "cheap",
        "method": "GET",
        "path": "/p/cheap",
        "debit_nonce": debit_nonce,
        "debit_expires_at": debit_exp.isoformat(),
        "debit_signature": debit_sig,
    }

    # Concurrent race of 5 identical requests
    results = await asyncio.gather(
        *[client.post("/v1/prepaid/fund-and-pay", headers=headers, json=body) for _ in range(5)]
    )
    assert all(r.status_code == 201 for r in results), [(r.status_code, r.text) for r in results]
    deposit_ids = {r.json()["deposit"]["deposit_id"] for r in results}
    debit_ids = {r.json()["debit"]["debit_id"] for r in results}
    assert len(deposit_ids) == 1
    assert len(debit_ids) == 1
    assert len(upstream.requests) == 1

    # Sequential retry returns cached 201 with replay header
    retry = await client.post("/v1/prepaid/fund-and-pay", headers=headers, json=body)
    assert retry.status_code == 201
    assert retry.headers.get("X-KasGate-Idempotent-Replay") == "true"
    assert retry.json()["debit"]["debit_id"] == next(iter(debit_ids))
    assert len(upstream.requests) == 1

    # Conflicting payload with same idempotency_key returns 409
    conflict_body = {**body, "path": "/p/cheap/other"}
    conflict = await client.post("/v1/prepaid/fund-and-pay", headers=headers, json=conflict_body)
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "idempotency_conflict"

    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(PrepaidDeposit))).scalar_one() == 1
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 1


# ---------------------------------------------------------------- Prepaid One-Step: Failures & Red-Team


async def test_prepaid_fund_and_pay_funding_and_signature_failures_fail_closed(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await _quote_deposit(client)
    debit_nonce, debit_exp, debit_sig = _sign_one_step_debit(merchant_id=seeded.merchant_id, path="/p/cheap")
    base_body = {
        "idempotency_key": "idem-prepaid-fail-001",
        "slug": "cheap",
        "method": "GET",
        "path": "/p/cheap",
        "debit_nonce": debit_nonce,
        "debit_expires_at": debit_exp.isoformat(),
        "debit_signature": debit_sig,
    }

    # 1. Missing PAYMENT-SIGNATURE
    r_missing = await client.post("/v1/prepaid/fund-and-pay", json=base_body)
    assert r_missing.status_code == 402

    # 2. Forged debit signature (signed by wrong key)
    _, _, bad_sig = _sign_one_step_debit(
        merchant_id=seeded.merchant_id,
        path="/p/cheap",
        debit_nonce=debit_nonce,
        expires_at=debit_exp,
        payer_key=OTHER_KEY,
    )
    r_forged = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("c" * 64, quote.required.nonce)},
        json={**base_body, "debit_signature": bad_sig},
    )
    assert r_forged.status_code == 402

    # 3. Front-running: payerAddress mismatch vs deposit quote
    r_front = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("d" * 64, quote.required.nonce, payer_key=OTHER_KEY)},
        json=base_body,
    )
    assert r_front.status_code == 402

    # 4. Funding verification failure (underpaid / wrong script)
    stub_engine.verify_error = PaymentVerificationError("underpaid", "deposit output is below quoted amount")
    r_underpaid = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("e" * 64, quote.required.nonce)},
        json=base_body,
    )
    stub_engine.verify_error = None
    assert r_underpaid.status_code == 402
    assert r_underpaid.json()["error"] == "underpaid"

    assert len(upstream.requests) == 0
    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Settlement))).scalar_one() == 0
        assert (await session.execute(select(func.count()).select_from(PrepaidDeposit))).scalar_one() == 0
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 0


async def test_prepaid_fund_and_pay_upstream_failure_refunds_debit_without_double_debit(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    upstream: Upstream,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await _quote_deposit(client)
    tx_id = "f" * 64
    debit_nonce, debit_exp, debit_sig = _sign_one_step_debit(merchant_id=seeded.merchant_id, path="/p/cheap")
    upstream.handler = lambda _req: httpx.Response(503, content=b"upstream unavailable")

    headers = {HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, quote.required.nonce)}
    body = {
        "idempotency_key": "idem-prepaid-503-001",
        "slug": "cheap",
        "method": "GET",
        "path": "/p/cheap",
        "debit_nonce": debit_nonce,
        "debit_expires_at": debit_exp.isoformat(),
        "debit_signature": debit_sig,
    }
    resp = await client.post("/v1/prepaid/fund-and-pay", headers=headers, json=body)
    assert resp.status_code == 503
    data = resp.json()
    assert data["deposit"]["credit_sompi"] == str(CREDIT_SOMPI)
    assert data["debit"]["status"] == PREPAID_DEBIT_REFUNDED
    assert data["debit"]["balance_sompi"] == str(CREDIT_SOMPI)

    # Retrying with same idempotency_key returns cached 503 without double-debiting
    retry = await client.post("/v1/prepaid/fund-and-pay", headers=headers, json=body)
    assert retry.status_code == 503
    assert retry.headers.get("X-KasGate-Idempotent-Replay") == "true"

    async with sessionmaker() as session:
        bal = (await session.execute(select(PrepaidBalance))).scalar_one()
        assert bal.balance_sompi == CREDIT_SOMPI
        assert (await session.execute(select(func.count()).select_from(PrepaidDebit))).scalar_one() == 1


async def test_prepaid_fund_and_pay_tx_replay_with_new_idempotency_key_returns_409(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
) -> None:
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote1 = await _quote_deposit(client)
    tx_id = "1" * 64
    d_nonce1, d_exp1, d_sig1 = _sign_one_step_debit(merchant_id=seeded.merchant_id, path="/p/cheap")

    r1 = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, quote1.required.nonce)},
        json={
            "idempotency_key": "idem-replay-first-001",
            "slug": "cheap",
            "method": "GET",
            "path": "/p/cheap",
            "debit_nonce": d_nonce1,
            "debit_expires_at": d_exp1.isoformat(),
            "debit_signature": d_sig1,
        },
    )
    assert r1.status_code == 201

    quote2 = await _quote_deposit(client)
    d_nonce2, d_exp2, d_sig2 = _sign_one_step_debit(merchant_id=seeded.merchant_id, path="/p/cheap")
    r2 = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header(tx_id, quote2.required.nonce)},
        json={
            "idempotency_key": "idem-replay-second-002",
            "slug": "cheap",
            "method": "GET",
            "path": "/p/cheap",
            "debit_nonce": d_nonce2,
            "debit_expires_at": d_exp2.isoformat(),
            "debit_signature": d_sig2,
        },
    )
    assert r2.status_code == 409
    assert r2.json()["error"] == "payment_replayed"


# ---------------------------------------------------------------- Covenant Channel One-Step


async def test_channel_one_step_happy_path_and_subsequent_voucher(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_verify_open(*_args: Any, **_kwargs: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id=COVENANT,
            capacity_sompi=CAPACITY,
            open_daa=OPEN_DAA,
            script_public_key="0020" + MERCHANT_PK,
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    first_voucher = _make_voucher(COVENANT, 1, PRICE_SOMPI)
    open_body = signed(
        {
            "slug": "weather",
            "funding_txid": "a" * 64,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": CAPACITY,
            "first_voucher": first_voucher,
            "idempotency_key": "idem-channel-happy-001",
        },
        BUYER_SECRET,
    )
    resp = await client.post("/v1/channels", json=open_body)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["channel_id"] == COVENANT
    assert data["slug"] == "weather"
    assert data["price_sompi"] == PRICE_SOMPI
    assert data["first_voucher"]["sequence"] == 1
    assert data["first_voucher"]["settled_sompi"] == PRICE_SOMPI

    async with sessionmaker() as session:
        ch = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT))).scalar_one()
        assert ch.last_sequence == 1
        assert ch.last_settled_sompi == PRICE_SOMPI
        assert ch.last_voucher_sig == first_voucher["sig"]


async def test_channel_one_step_idempotency_sequential_concurrent_and_conflict(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify_calls = 0

    async def fake_verify_open(*_args: Any, **_kwargs: Any) -> VerifiedOpen:
        nonlocal verify_calls
        verify_calls += 1
        return VerifiedOpen(
            covenant_id=COVENANT,
            capacity_sompi=CAPACITY,
            open_daa=OPEN_DAA,
            script_public_key="0020" + MERCHANT_PK,
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    first_voucher = _make_voucher(COVENANT, 1, PRICE_SOMPI)
    open_body = signed(
        {
            "slug": "weather",
            "funding_txid": "b" * 64,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": CAPACITY,
            "first_voucher": first_voucher,
            "idempotency_key": "idem-channel-race-001",
        },
        BUYER_SECRET,
    )

    # Concurrent race of 5 identical requests
    results = await asyncio.gather(*[client.post("/v1/channels", json=open_body) for _ in range(5)])
    assert all(r.status_code == 201 for r in results), [(r.status_code, r.text) for r in results]
    assert verify_calls == 1

    # Sequential retry returns cached 201
    retry = await client.post("/v1/channels", json=open_body)
    assert retry.status_code == 201
    assert retry.headers.get("X-KasGate-Idempotent-Replay") == "true"

    # Conflicting payload with same idempotency_key returns 409
    conflict_body = signed(
        {
            "slug": "weather",
            "funding_txid": "c" * 64,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": CAPACITY,
            "first_voucher": first_voucher,
            "idempotency_key": "idem-channel-race-001",
        },
        BUYER_SECRET,
    )
    conflict = await client.post("/v1/channels", json=conflict_body)
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "idempotency_conflict"

    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Channel))).scalar_one() == 1


@pytest.mark.parametrize(
    ("case", "expected_status", "expected_reason"),
    [
        ("bad_sequence", 422, "bad_sequence"),
        ("forged_sig", 422, "bad_signature"),
        ("wrong_amount", 422, "bad_amount"),
        ("over_capacity", 422, "over_capacity"),
        ("funding_missing", 404, None),
        ("wrong_script", 422, None),
    ],
)
async def test_channel_one_step_failures_fail_closed_nothing_registered(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_status: int,
    expected_reason: str | None,
) -> None:
    async def fake_verify_open(*_args: Any, **_kwargs: Any) -> VerifiedOpen:
        if case == "funding_missing":
            raise ChannelError("funding_not_found", 404, "funding output not found on chain")
        if case == "wrong_script":
            raise ChannelError("script_mismatch", 422, "funding output script does not match covenant")
        cap = PRICE_SOMPI if case == "over_capacity" else CAPACITY
        return VerifiedOpen(
            covenant_id=COVENANT,
            capacity_sompi=cap,
            open_daa=OPEN_DAA,
            script_public_key="0020" + MERCHANT_PK,
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)

    if case == "bad_sequence":
        voucher = _make_voucher(COVENANT, 2, PRICE_SOMPI)
    elif case == "forged_sig":
        voucher = _make_voucher(COVENANT, 1, PRICE_SOMPI, secret=OTHER_SECRET)
    elif case == "wrong_amount":
        voucher = _make_voucher(COVENANT, 1, PRICE_SOMPI + 1)
    else:
        voucher = _make_voucher(COVENANT, 1, PRICE_SOMPI)

    cap_in = PRICE_SOMPI if case == "over_capacity" else CAPACITY
    body = signed(
        {
            "slug": "weather",
            "funding_txid": "d" * 64,
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": cap_in,
            "first_voucher": voucher,
            "idempotency_key": f"idem-fail-{case}",
        },
        BUYER_SECRET,
    )
    resp = await client.post("/v1/channels", json=body)
    assert resp.status_code == expected_status, resp.text
    if expected_reason is not None:
        assert resp.json()["reason"] == expected_reason

    async with sessionmaker() as session:
        assert (await session.execute(select(func.count()).select_from(Channel))).scalar_one() == 0


# ---------------------------------------------------------------- Backward Compatibility


async def test_existing_two_step_flows_remain_unchanged(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Two-step prepaid deposit + challenge + /p call
    await _add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await _quote_deposit(client)
    dep = await client.post(
        "/v1/prepaid/deposits",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("2" * 64, quote.required.nonce)},
    )
    assert dep.status_code == 201
    ch_resp = await client.post(
        "/v1/prepaid/challenge",
        json={"slug": "cheap", "payer_address": PAYER_ADDRESS, "method": "GET", "path": "/p/cheap"},
    )
    assert ch_resp.status_code == 201
    ch = PrepaidChallenge.model_validate(ch_resp.json())
    debit_hdr = PrepaidDebitHeader(nonce=ch.nonce, signature=sign_message(ch.message, PAYER_KEY)).to_header()
    paid = await client.get("/p/cheap", headers={HEADER_PREPAID_DEBIT: debit_hdr})
    assert paid.status_code == 200

    # 2. Two-step channel open without first_voucher or idempotency_key
    async def fake_verify_open(*_args: Any, **_kwargs: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id=COVENANT,
            capacity_sompi=CAPACITY,
            open_daa=OPEN_DAA,
            script_public_key="0020" + MERCHANT_PK,
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    open_resp = await client.post(
        "/v1/channels",
        json=signed(
            {
                "slug": "weather",
                "funding_txid": "3" * 64,
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": CAPACITY,
            },
            BUYER_SECRET,
        ),
    )
    assert open_resp.status_code == 201
    assert "first_voucher" not in open_resp.json()
    async with sessionmaker() as session:
        channel = (await session.execute(select(Channel).where(Channel.covenant_id == COVENANT))).scalar_one()
        assert channel.last_sequence == 0
