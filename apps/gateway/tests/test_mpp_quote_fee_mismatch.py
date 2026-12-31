"""MPP charge quotes must use the endpoint's fee rate."""

from dataclasses import replace
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import proxy
from app.config import get_settings
from app.models import Endpoint
from app.mpp import MppChargeQuote, StoredMppChallenge, quoted_charge_terms
from app.schemas import compute_fee_split
from tests.conftest import Seed, Upstream
from tests.test_kasrelay_mainnet_challenges import (
    KAS,
    TREASURY,
    configure,
    k402_entry,
)
from tests.test_mpp_kaspa import _encode_credential, _parse_www_authenticate_headers


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
@pytest.mark.parametrize("relay", [True, False], ids=["kasrelay", "standard"])
@pytest.mark.parametrize("case", ["fee_mismatch", "wrong_merchant"])
async def test_mpp_quote_fee_rate(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    network: str,
    relay: bool,
    case: str,
) -> None:
    price = 100 * KAS
    if network == "kaspa:mainnet":
        settings = get_settings()
        monkeypatch.setattr(settings, "kaspa_network", network)
        monkeypatch.setattr(settings, "kasgate_treasury_address", TREASURY)
        await configure(sessionmaker, seeded, price, relay=relay)
        wrong_merchant = TREASURY
    else:
        async with sessionmaker() as session:
            endpoint = await session.get(Endpoint, seeded.endpoint_id)
            assert endpoint is not None
            endpoint.price_sompi = price
            endpoint.agent_roles = ["kaspa-node"] if relay else []
            await session.commit()
        wrong_merchant = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"

    response = await client.get(f"/p/{seeded.slug}")
    assert response.status_code == 402, response.text
    charge = _parse_www_authenticate_headers(response)["charge"]
    offer = k402_entry(response)
    bps = 150 if relay else 100
    other = compute_fee_split(price, fee_bps=250 - bps)

    original = quoted_charge_terms

    def quoted(stored: StoredMppChallenge) -> MppChargeQuote | None:
        quote = original(stored)
        assert quote is not None
        if case == "fee_mismatch":
            return replace(quote, merchant_amount_sompi=other.merchant_sompi, fee_amount_sompi=other.fee_sompi)
        if case == "wrong_merchant":
            return replace(quote, merchant_address=wrong_merchant)
        return quote

    monkeypatch.setattr(proxy, "quoted_charge_terms", quoted)
    tx_id = "a5" * 32
    paid = await client.get(
        f"/p/{seeded.slug}",
        headers={"Authorization": _encode_credential(charge, {"type": "txid", "txid": tx_id})},
    )

    assert paid.status_code == 402, paid.text
    body = paid.json()
    if case == "fee_mismatch":
        assert body["error"] == "fee_rate_mismatch", paid.text
        assert body["message"] == "the MPP charge challenge uses a different fee rate; pay the fresh challenge"
        fresh = k402_entry(paid)
        assert fresh.fee_sompi == compute_fee_split(fresh.total_sompi, fee_bps=bps).fee_sompi
        assert fresh.payment_id != offer.payment_id
        assert "charge" in _parse_www_authenticate_headers(paid)
    else:
        assert body["error"] == "payment_expired", paid.text
        assert (
            body["message"] == "the MPP charge challenge no longer matches its payment offer; pay the fresh challenge"
        )
    assert await redis.get(proxy.k402_lock_key(offer.payment_id)) is None
    assert upstream.requests == []
