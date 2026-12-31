"""Mainnet payment challenges use the endpoint's fee rate, including KasRelay at 150 bps."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from kaspa import Address, PaymentOutput, PrivateKey, Transaction, create_transactions
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import proxy
from app.config import get_settings
from app.models import Endpoint, Merchant
from app.schemas import HEADER_K402_PAYMENT, HEADER_PAYMENT_REQUIRED, K402_TAG_SPACE, K402UtxoOffer, PaymentRequired
from tests.conftest import Seed
from tests.test_k402 import FakeNode, _script_hex, make_engine

KAS = 100_000_000
MERCHANT_KEY = PrivateKey("0b" * 32)
TREASURY_KEY = PrivateKey("0c" * 32)
PAYER_KEY = PrivateKey("0d" * 32)
MERCHANT = MERCHANT_KEY.to_address("mainnet").to_string()
TREASURY = TREASURY_KEY.to_address("mainnet").to_string()

THRESHOLD = 1_333_333_333
PRICES = [60_000_000, THRESHOLD - 1, THRESHOLD, THRESHOLD + 1, 20 * KAS, 20 * KAS + 1, 100 * KAS, 10_000 * KAS]


def expected_fee(total: int, bps: int) -> int:
    return max((total * bps + 9_999) // 10_000, 20_000_000)


@pytest.fixture
def mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "kaspa_network", "kaspa:mainnet")
    monkeypatch.setattr(settings, "kasgate_treasury_address", TREASURY)


@pytest.fixture
def node(app: FastAPI, mainnet: None) -> Iterator[FakeNode]:
    fake = FakeNode()
    app.state.engine = make_engine(fake)
    yield fake


async def configure(maker: async_sessionmaker[AsyncSession], seeded: Seed, price: int, *, relay: bool) -> None:
    async with maker() as session:
        merchant = await session.get(Merchant, seeded.merchant_id)
        endpoint = await session.get(Endpoint, seeded.endpoint_id)
        assert merchant is not None and endpoint is not None
        merchant.kaspa_address = MERCHANT
        endpoint.price_sompi = price
        endpoint.agent_roles = ["kaspa-node"] if relay else []
        await session.commit()


def k402_entry(response: httpx.Response) -> K402UtxoOffer:
    return K402UtxoOffer.model_validate(
        next(item for item in response.json()["accepts"] if item.get("scheme") == "kaspa-utxo")
    )


@pytest.mark.parametrize("relay", [True, False], ids=["kasrelay", "standard"])
@pytest.mark.parametrize("price", PRICES)
async def test_mainnet_challenge_uses_endpoint_fee(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    mainnet: None,
    monkeypatch: pytest.MonkeyPatch,
    relay: bool,
    price: int,
) -> None:
    # Use the exact price for both challenges so each boundary is tested without a random tag.
    monkeypatch.setattr(proxy, "new_k402_tag", lambda: 0)
    await configure(sessionmaker, seeded, price, relay=relay)
    response = await client.get(f"/p/{seeded.slug}")
    assert response.status_code == 402, response.text
    required = PaymentRequired.from_header(response.headers[HEADER_PAYMENT_REQUIRED])
    offer = k402_entry(response)
    bps = 150 if relay else 100

    assert required.network == "kaspa:mainnet"
    assert int(required.amount) == price
    assert required.fee_version == 2 and required.fee_bps == bps
    assert required.fee_amount_sompi == expected_fee(price, bps)
    assert required.merchant_amount_sompi + required.fee_amount_sompi == price
    assert required.payTo == MERCHANT and required.platformFee.feeTo == TREASURY

    assert offer.network == "mainnet"
    assert 0 <= offer.total_sompi - price < K402_TAG_SPACE
    assert offer.fee_sompi == expected_fee(offer.total_sompi, bps)
    assert offer.merchant_sompi + offer.fee_sompi == offer.total_sompi
    assert offer.pay_to == MERCHANT and offer.facilitator_fee.to == TREASURY

    stored = await proxy._load_challenge(redis, required.nonce, expected_fee_bps=bps)
    assert stored is not None and stored.required == required
    stored_offer = await proxy._load_k402_offer(redis, offer.payment_id)
    assert stored_offer is not None and stored_offer.offer == offer


def payment(offer: K402UtxoOffer) -> Transaction:
    amount = offer.total_sompi + 10 * KAS
    payer_script = _script_hex(PAYER_KEY.to_address("mainnet"))
    entries = [
        {
            "address": PAYER_KEY.to_address("mainnet").to_string(),
            "outpoint": {"transactionId": "ab" * 32, "index": 0},
            "amount": amount,
            "scriptPublicKey": {"version": 0, "script": payer_script},
            "blockDaaScore": 1,
            "isCoinbase": False,
            "covenantId": None,
        }
    ]
    outputs = [
        PaymentOutput(Address(offer.pay_to), offer.merchant_sompi),
        PaymentOutput(Address(offer.facilitator_fee.to), offer.fee_sompi),
    ]
    bundle = create_transactions(
        network_id="mainnet",
        entries=entries,
        outputs=outputs,
        change_address=PAYER_KEY.to_address("mainnet"),
        priority_fee=0,
    )
    pending = bundle["transactions"][-1]
    pending.sign([PAYER_KEY])
    signed: Transaction = pending.transaction
    return signed


@pytest.mark.parametrize("relay", [True, False], ids=["kasrelay", "standard"])
@pytest.mark.parametrize("mismatch", [False, True], ids=["matching", "mismatch"])
async def test_mainnet_settlement_loads_stored_offer_and_enforces_endpoint_fee(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    node: FakeNode,
    relay: bool,
    mismatch: bool,
) -> None:
    await configure(sessionmaker, seeded, 100 * KAS, relay=relay)
    response = await client.get(f"/p/{seeded.slug}")
    assert response.status_code == 402, response.text
    offer = k402_entry(response)
    bps = 150 if relay else 100
    if mismatch:
        other = 250 - bps
        fee = expected_fee(offer.total_sompi, other)
        wire = offer.model_dump(mode="json")
        wire["amount_sompi"] = str(offer.total_sompi - fee)
        wire["facilitator_fee"]["sompi"] = str(fee)
        key = proxy.k402_offer_key(offer.payment_id)
        record = json.loads(await redis.get(key))
        record["offer"] = wire
        await redis.set(key, json.dumps(record))
        offer = K402UtxoOffer.model_validate(wire)

    tx = payment(offer)
    node.add_to_mempool(tx)
    paid = await client.get(
        f"/p/{seeded.slug}",
        headers={HEADER_K402_PAYMENT: f"kaspa-utxo {tx.id} {offer.payment_id}"},
    )
    if mismatch:
        assert paid.status_code == 402, paid.text
        assert paid.json()["error"] == "fee_rate_mismatch", paid.text
        fresh = k402_entry(paid)
        assert fresh.fee_sompi == expected_fee(fresh.total_sompi, bps)
    else:
        assert paid.status_code == 200, paid.text


@pytest.mark.parametrize("bps", [0, 75, 101, 149])
def test_mainnet_k402_rejects_unsupported_fee_rates(mainnet: None, bps: int) -> None:
    total = 100 * KAS
    fee = expected_fee(total, bps)
    with pytest.raises(ValueError):
        K402UtxoOffer.model_validate(
            {
                "network": "mainnet",
                "amount_sompi": str(total - fee),
                "pay_to": MERCHANT,
                "payment_id": "p_0123456789abcdef",
                "expires": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
                "facilitator_fee": {"sompi": str(fee), "to": TREASURY},
            }
        )
