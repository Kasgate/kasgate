"""Stored payment challenges and prepaid deposit quotes only accept the endpoint fee rate."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app import prepaid, proxy
from app.schemas import HEADER_PAYMENT_SIGNATURE, PaymentRequired, compute_fee_split, min_price_sompi, new_payment_nonce
from tests.conftest import MERCHANT_ADDRESS, PAYER_ADDRESS, Seed, make_signature_header
from tests.test_fees_v2 import raw_required
from tests.test_kasrelay_round2_redteam import _kasrelay
from tests.test_prepaid import post_deposit, quote_deposit

AMOUNT = 10_000_000_000


def _challenge(fee_bps: int) -> PaymentRequired:
    return PaymentRequired.for_endpoint(
        AMOUNT, MERCHANT_ADDRESS, new_payment_nonce(), datetime.now(UTC) + timedelta(minutes=5), fee_bps=fee_bps
    )


def _replace_rate(record: dict[str, Any], fee_bps: int) -> str:
    required = record["required"]
    split = compute_fee_split(int(required["amount"]), fee_bps=fee_bps)
    required["platformFee"]["feeAmount"] = str(split.fee_sompi)
    required["extra"] = {**(required.get("extra") or {}), "feeVersion": 2, "feeBps": fee_bps}
    return json.dumps(record)


@pytest.mark.parametrize("fee_bps", [1, 50, 99, 100, 101, 150])
async def test_stored_challenges_accept_only_standard_or_expected_kasrelay_rate(redis: Any, fee_bps: int) -> None:
    required = _challenge(fee_bps)
    await redis.set(
        proxy.nonce_key(required.nonce),
        json.dumps({"slug": "weather", "required": required.model_dump(mode="json", exclude_none=True)}),
    )
    await redis.set(
        proxy.prepaid_deposit_key(required.nonce),
        json.dumps(
            {
                "slug": "weather",
                "payerAddress": PAYER_ADDRESS,
                "required": required.model_dump(mode="json", exclude_none=True),
            }
        ),
    )

    loaded = await proxy._load_challenge(redis, required.nonce)
    assert (loaded is not None) == (fee_bps == 100)
    relay = await proxy._load_challenge(redis, required.nonce, expected_fee_bps=150)
    assert (relay is not None) == (fee_bps == 150)
    deposit = await prepaid._load_deposit_challenge(redis, required.nonce)
    assert (deposit is not None) == (fee_bps in (100, 150))


@pytest.mark.parametrize("kasrelay", [False, True])
@pytest.mark.parametrize("mismatch", [False, True])
async def test_payment_and_deposit_enforce_endpoint_fee_rate(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, kasrelay: bool, mismatch: bool
) -> None:
    slug = seeded.slug
    if kasrelay:
        slug = "stored-fee-relay"
        await _kasrelay(client, seeded, slug)
    expected = 150 if kasrelay else 100
    actual = (250 - expected) if mismatch else expected

    response = await client.get(f"/p/{slug}")
    assert response.status_code == 402, response.text
    challenge = raw_required(response)
    assert challenge["extra"]["feeBps"] == expected
    key = proxy.nonce_key(challenge["nonce"])
    if actual != expected:
        # Use an amount above the minimum fee so the altered rate changes the fee amount.
        challenge_record = json.loads(await redis.get(key))
        altered = _challenge(actual).model_dump(mode="json", exclude_none=True)
        altered["nonce"] = challenge["nonce"]
        altered["payTo"] = challenge_record["required"]["payTo"]
        challenge_record["required"] = altered
        await redis.set(key, json.dumps(challenge_record))
    paid = await client.get(
        f"/p/{slug}",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("a1" * 32, challenge["nonce"])},
    )
    assert paid.status_code == (402 if mismatch else 200), paid.text

    quote = await quote_deposit(client, AMOUNT, slug=slug)
    assert quote.required.fee_bps == expected
    deposit_key = proxy.prepaid_deposit_key(quote.required.nonce)
    record = json.loads(await redis.get(deposit_key))
    await redis.set(deposit_key, _replace_rate(record, actual))
    deposited = await post_deposit(client, quote, tx_id="a2" * 32)
    assert deposited.status_code == (402 if mismatch else 201), deposited.text


def test_direct_l1_minimum_is_six_tenths_of_kas() -> None:
    assert min_price_sompi() == 60_000_000
    assert compute_fee_split(60_000_000, fee_bps=100).fee_sompi == 20_000_000
    with pytest.raises(ValueError):
        compute_fee_split(59_999_999, fee_bps=100)
