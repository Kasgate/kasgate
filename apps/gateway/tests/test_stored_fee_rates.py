"""Stored payment challenges and prepaid deposit quotes only accept the endpoint fee rate."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import prepaid, proxy
from app.config import get_settings
from app.schemas import HEADER_PAYMENT_SIGNATURE, PaymentRequired, compute_fee_split, min_price_sompi, new_payment_nonce
from tests import test_one_step_fund_and_pay as one_step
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

    if fee_bps == 100:
        assert await proxy._load_challenge(redis, required.nonce) is not None
    else:
        with pytest.raises(proxy.FeeRateMismatchError):
            await proxy._load_challenge(redis, required.nonce)
    if fee_bps == 150:
        assert await proxy._load_challenge(redis, required.nonce, expected_fee_bps=150) is not None
    else:
        with pytest.raises(proxy.FeeRateMismatchError):
            await proxy._load_challenge(redis, required.nonce, expected_fee_bps=150)
    if fee_bps in (100, 150):
        assert await prepaid._load_deposit_challenge(redis, required.nonce) is not None
    else:
        with pytest.raises(proxy.FeeRateMismatchError):
            await prepaid._load_deposit_challenge(redis, required.nonce)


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
    if mismatch:
        assert paid.json()["error"] == "fee_rate_mismatch", paid.text
        fresh = raw_required(paid)
        assert fresh["nonce"] != challenge["nonce"]
        assert fresh["extra"]["feeBps"] == expected

    quote = await quote_deposit(client, AMOUNT, slug=slug)
    assert quote.required.fee_bps == expected
    deposit_key = proxy.prepaid_deposit_key(quote.required.nonce)
    record = json.loads(await redis.get(deposit_key))
    await redis.set(deposit_key, _replace_rate(record, actual))
    deposited = await post_deposit(client, quote, tx_id="a2" * 32)
    assert deposited.status_code == (402 if mismatch else 201), deposited.text
    if mismatch:
        assert deposited.json()["error"] == "fee_rate_mismatch", deposited.text


def test_direct_l1_minimum_is_six_tenths_of_kas() -> None:
    assert min_price_sompi() == 60_000_000
    assert compute_fee_split(60_000_000, fee_bps=100).fee_sompi == 20_000_000
    with pytest.raises(ValueError):
        compute_fee_split(59_999_999, fee_bps=100)


@pytest.mark.parametrize("expired", [False, True])
async def test_deposit_unsupported_rate_is_specific_unless_expired(
    client: httpx.AsyncClient, seeded: Seed, redis: Any, expired: bool
) -> None:
    quote = await quote_deposit(client, AMOUNT, slug=seeded.slug)
    key = proxy.prepaid_deposit_key(quote.required.nonce)
    record = json.loads(_replace_rate(json.loads(await redis.get(key)), 75))
    if expired:
        record["required"]["expiresAt"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await redis.set(key, json.dumps(record))
    response = await post_deposit(client, quote, tx_id="a3" * 32)
    assert response.status_code == 402, response.text
    assert response.json()["error"] == ("payment_expired" if expired else "fee_rate_mismatch"), response.text


async def test_expired_mismatched_challenge_and_unknown_nonce_remain_expired(
    client: httpx.AsyncClient, seeded: Seed, redis: Any
) -> None:
    required = _challenge(150)
    document = required.model_dump(mode="json", exclude_none=True)
    document["expiresAt"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await redis.set(proxy.nonce_key(required.nonce), json.dumps({"slug": seeded.slug, "required": document}))
    for index, nonce in enumerate((required.nonce, new_payment_nonce())):
        response = await client.get(
            f"/p/{seeded.slug}",
            headers={HEADER_PAYMENT_SIGNATURE: make_signature_header(f"{index + 1:02x}" * 32, nonce)},
        )
        assert response.status_code == 402, response.text
        assert response.json()["error"] == "payment_expired", response.text


@pytest.mark.parametrize("deposit_rate", [75, 150])
async def test_fund_and_pay_reports_fee_rate_mismatch(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    redis: Any,
    deposit_rate: int,
) -> None:
    await one_step._add_prepaid_endpoint(sessionmaker, seeded.merchant_id)
    quote = await one_step._quote_deposit(client, AMOUNT)
    key = proxy.prepaid_deposit_key(quote.required.nonce)
    await redis.set(key, _replace_rate(json.loads(await redis.get(key)), deposit_rate))
    debit_nonce, debit_exp, debit_sig = one_step._sign_one_step_debit(merchant_id=seeded.merchant_id)
    response = await client.post(
        "/v1/prepaid/fund-and-pay",
        headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("a4" * 32, quote.required.nonce)},
        json={
            "idempotency_key": "idem-fee-rate-mismatch-001",
            "slug": "cheap",
            "method": "GET",
            "path": "/p/cheap",
            "debit_nonce": debit_nonce,
            "debit_expires_at": debit_exp.isoformat(),
            "debit_signature": debit_sig,
        },
    )
    assert response.status_code == 402, response.text
    assert response.json()["error"] == "fee_rate_mismatch", response.text


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
@pytest.mark.parametrize("kasrelay", [False, True])
@pytest.mark.parametrize("mismatch", [False, True])
async def test_k402_offer_fee_is_checked_on_both_networks(
    client: httpx.AsyncClient,
    seeded: Seed,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    network: str,
    kasrelay: bool,
    mismatch: bool,
) -> None:
    slug = seeded.slug
    if kasrelay:
        slug = "offer-fee-relay"
        await _kasrelay(client, seeded, slug)
    response = await client.get(f"/p/{slug}")
    assert response.status_code == 402, response.text
    entry = next(item for item in response.json()["accepts"] if item.get("scheme") == "kaspa-utxo")
    key = proxy.k402_offer_key(entry["payment_id"])
    record = json.loads(await redis.get(key))
    expected = 150 if kasrelay else 100
    actual = (250 - expected) if mismatch else expected
    split = compute_fee_split(AMOUNT, fee_bps=actual)
    record["offer"]["amount_sompi"] = str(split.merchant_sompi)
    record["offer"]["facilitator_fee"]["sompi"] = str(split.fee_sompi)
    await redis.set(key, json.dumps(record))

    # Keep the synthetic Testnet addresses readable while exercising settlement under either network name.
    stored = await proxy._load_k402_offer(redis, entry["payment_id"])
    assert stored is not None

    async def load_offer(*args: Any, **kwargs: Any) -> proxy.StoredK402Offer:
        return stored

    settings = get_settings().model_copy(update={"kaspa_network": network})
    monkeypatch.setattr(proxy, "_load_k402_offer", load_offer)
    monkeypatch.setattr(proxy, "get_settings", lambda: settings)

    passed: list[bool] = []
    original_binding = proxy._private_binding_error

    def binding(*args: Any, **kwargs: Any) -> str | None:
        passed.append(True)
        # Stop before settlement so the test isolates the fee check on both networks.
        return original_binding(*args, **kwargs) or "stopped after the fee check"

    monkeypatch.setattr(proxy, "_private_binding_error", binding)

    async def challenge_error(
        request: Any,
        redis: Any,
        endpoint: Any,
        merchant_address: Any,
        oracle: Any,
        error: str,
        message: str,
        **kwargs: Any,
    ) -> JSONResponse:
        return JSONResponse(status_code=402, content={"error": error, "message": message})

    monkeypatch.setattr(proxy, "_challenge_error", challenge_error)
    paid = await client.get(f"/p/{slug}", headers={"X-K402-Payment": f"kaspa-utxo {'a5' * 32} {entry['payment_id']}"})
    assert paid.status_code == 402, paid.text
    if mismatch:
        assert paid.json()["error"] == "fee_rate_mismatch", paid.text
        assert passed == []
    else:
        assert passed == [True], paid.text
        assert paid.json()["error"] != "fee_rate_mismatch", paid.text
