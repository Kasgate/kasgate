"""Fee schedule v2: Pay 0.75 % / 0 % launch tier, 402 handshake (v2 100 bps on every network), cut-offs,
minimum vault close, itemized swap spread and the public /v1/fees schedule."""

import base64
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from kaspa import PrivateKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import fees, schemas
from app.channel_gateway import min_closable_settled_sompi, vault_closable
from app.channels.status import closable
from app.config import get_settings
from app.fees import (
    HEADER_FEE_VERSION,
    MIN_VAULT_CLOSE_SOMPI,
    PAY_DIRECT_L1_MIN_SOMPI,
    X402_DIRECT_L1_MIN_SOMPI,
    X402_FEE_BPS_V1,
    X402_FEE_BPS_V2,
    parse_fee_version,
    pay_fee_sompi,
    pay_settlement_route,
    percentage_fee_sompi,
    x402_settlement_route,
)
from app.kaspa_engine import minimum_fee_sompi
from app.models import Settlement
from app.pay_orders import pay_figures, platform_fee_sompi
from app.proxy import k402_offer_key, nonce_key
from app.schemas import (
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    MIN_CHANNEL_PRICE_SOMPI,
    K402UtxoOffer,
    PaymentRequired,
    PaymentResponse,
    compute_fee_split,
    stablecoin_fee_lines,
)
from app.swap.types import protocol_fee_sompi
from tests.conftest import (
    PAYER_ADDRESS,
    PRICE_SOMPI,
    TREASURY,
    Seed,
    SettingsOverride,
    StubEngine,
    make_signature_header,
    seed_endpoint,
)

V2 = {HEADER_FEE_VERSION: "2"}
TX = "cd" * 32


def raw_required(response: httpx.Response) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(base64.b64decode(response.headers[HEADER_PAYMENT_REQUIRED]))
    if "accepts" in data:
        return next(entry for entry in data["accepts"] if entry.get("scheme") == "kaspa-exact-v1")
    return data


# ---------------------------------------------------------------- pure fee math


def test_fee_version_parsing_testnet_and_mainnet() -> None:
    tn10, main = "kaspa:testnet-10", "kaspa:mainnet"
    assert parse_fee_version(None, tn10) == 2
    assert parse_fee_version("1", tn10) == 2
    assert parse_fee_version(" 2 ", tn10) == 2
    assert parse_fee_version("3", tn10) is None
    assert parse_fee_version("v2", tn10) is None
    # Mainnet is v2-only: no 150 bps fallback whatever the client sends.
    assert parse_fee_version(None, main) == 2
    assert parse_fee_version("1", main) == 2
    assert parse_fee_version("2", main) == 2
    assert parse_fee_version("9", main) is None


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
def test_current_fee_version_is_always_v2(monkeypatch: pytest.MonkeyPatch, network: str) -> None:
    import app.config

    monkeypatch.setattr(app.config, "get_settings", lambda: SimpleNamespace(kaspa_network=network))
    token = fees.set_fee_version(1)
    try:
        assert fees.current_fee_version() == 2
        assert fees.x402_fee_bps() == X402_FEE_BPS_V2
    finally:
        fees._fee_version.reset(token)  # type: ignore[arg-type]


def test_percentage_fee_zero_bps_is_zero_not_the_minimum() -> None:
    assert percentage_fee_sompi(10 * 100_000_000, 0, 20_000_000) == 0
    assert percentage_fee_sompi(1, 0, 20_000_000) == 0
    assert percentage_fee_sompi(10 * 100_000_000, 75, 20_000_000) == 20_000_000  # min applies below 26.67 KAS


def test_pay_cutoff_is_where_075_percent_meets_the_minimum() -> None:
    assert PAY_DIRECT_L1_MIN_SOMPI == 2_667_000_000
    assert percentage_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI, 75, 20_000_000) == 20_002_500  # exactly 0.75 %
    assert percentage_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI - 1_000_000, 75, 20_000_000) == 20_000_000
    assert pay_settlement_route(PAY_DIRECT_L1_MIN_SOMPI) == "direct_l1"
    assert pay_settlement_route(PAY_DIRECT_L1_MIN_SOMPI - 1) == "vault_voucher"


def test_402_cutoff_is_where_one_percent_meets_the_minimum() -> None:
    assert X402_DIRECT_L1_MIN_SOMPI == 2_000_000_000
    assert compute_fee_split(X402_DIRECT_L1_MIN_SOMPI, fee_bps=X402_FEE_BPS_V2).fee_sompi == 20_000_000
    assert x402_settlement_route(X402_DIRECT_L1_MIN_SOMPI) == "direct_l1"
    assert x402_settlement_route(X402_DIRECT_L1_MIN_SOMPI - 1) == "vault_voucher"


def test_compute_fee_split_v1_and_v2() -> None:
    assert compute_fee_split(PRICE_SOMPI, fee_bps=X402_FEE_BPS_V2).fee_sompi == 20_000_000
    assert compute_fee_split(PRICE_SOMPI, fee_bps=X402_FEE_BPS_V1).fee_sompi == 30_000_000
    v2 = compute_fee_split(10_000_000_000, fee_bps=X402_FEE_BPS_V2)
    assert (v2.fee_sompi, v2.merchant_sompi) == (100_000_000, 9_900_000_000)
    assert minimum_fee_sompi(10_000_000_000, 20_000_000, X402_FEE_BPS_V2) == 100_000_000
    assert minimum_fee_sompi(10_000_000_000, 20_000_000, X402_FEE_BPS_V2) == 100_000_000
    with pytest.raises(ValueError):
        compute_fee_split(PRICE_SOMPI, fee_bps=151)


def test_min_vault_close_is_041_kas() -> None:
    assert MIN_VAULT_CLOSE_SOMPI == 41_000_000
    assert min_closable_settled_sompi() == 41_000_000
    assert MIN_CHANNEL_PRICE_SOMPI == 41_000_000
    assert closable(40_000_000)  # the on-chain contract rule is unchanged
    assert not vault_closable(40_000_000)
    assert not vault_closable(40_999_999)
    assert vault_closable(41_000_000)


def test_swap_protocol_fee_zero_tier_and_itemized_spread() -> None:
    assert protocol_fee_sompi(1_000_000_000, 0, 20_000_000) == 0
    assert protocol_fee_sompi(10_000_000_000, 75, 20_000_000) == 75_000_000
    lines = stablecoin_fee_lines(
        swap_input_sompi=10_000_000_000,
        protocol_fee_sompi=75_000_000,
        spread_bps=50,
        max_spread_bps=200,
        platform_fee_bps=75,
    )
    kinds = [line.kind for line in lines]
    assert kinds == ["swap_input", "swap_spread", "kasgate_fee", "network_fee"]
    spread, fee, network = lines[1], lines[2], lines[3]
    assert (spread.amount_sompi, spread.bps, spread.max_bps, spread.included_in) == (50_000_000, 50, 200, "swap_input")
    assert (fee.amount_sompi, fee.bps) == (75_000_000, 75)
    assert network.pass_through is True and network.amount_sompi is None


# ---------------------------------------------------------------- KasGate Pay


def test_pay_default_is_075_percent_and_waived_under_26_67_kas() -> None:
    assert platform_fee_sompi(10_000_000_000) == 75_000_000  # exactly 0.75 %
    assert platform_fee_sompi(1_000_000_000) == 0  # 10 KAS: waived, no treasury output
    # The waiver ends where ceil(gross * 75 / 10_000) reaches the 0.2 KAS minimum (just under 26.67 KAS).
    assert platform_fee_sompi(2_666_666_533) == 0
    assert platform_fee_sompi(2_666_666_534) == 20_000_000
    assert platform_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI) == 20_002_500
    assert pay_fee_sompi(10_000_000_000, 0, 20_000_000) == 0
    assert protocol_fee_sompi(1_000_000_000, 75, 20_000_000) == 0  # stablecoin settlement: single output
    assert protocol_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI, 75, 20_000_000) == 20_002_500
    figures = pay_figures(1_000_000_000, __import__("decimal").Decimal("1.00"), __import__("decimal").Decimal("0.1"))
    assert (figures.platform_fee_sompi, figures.net_settlement_sompi) == (0, 1_000_000_000)


def test_pay_zero_launch_tier_has_no_fee(override_settings: SettingsOverride) -> None:
    override_settings(platform_fee_bps=0)
    assert platform_fee_sompi(1_000_000_000) == 0
    assert platform_fee_sompi(50_000_000_000) == 0
    figures = pay_figures(1_000_000_000, __import__("decimal").Decimal("1.00"), __import__("decimal").Decimal("0.1"))
    assert figures.platform_fee_sompi == 0
    assert figures.net_settlement_sompi == 1_000_000_000
    assert figures.as_session_fields()["platform_fee_bps"] == 0
    assert figures.as_session_fields()["settlement_route"] == "vault_voucher"


# ---------------------------------------------------------------- 402 handshake over HTTP


HEADERS = [None, "1", "2"]


def fee_headers(value: str | None) -> dict[str, str]:
    return {} if value is None else {HEADER_FEE_VERSION: value}


@pytest.mark.parametrize("header", HEADERS)
@pytest.mark.parametrize(
    ("price", "expected_fee"),
    [
        (1_000_000_000, 20_000_000),  # minimum 0.2 KAS
        (3_000_000_001, 30_000_001),  # 1 % rounded up to a whole sompi
        (10_000_000_000, 100_000_000),
    ],
)
async def test_every_testnet_header_choice_gets_v2_and_settles_at_v2(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    header: str | None,
    price: int,
    expected_fee: int,
) -> None:
    seed = await seed_endpoint(sessionmaker, price_sompi=price)
    challenge = await client.get("/p/weather", headers=fee_headers(header))
    assert challenge.status_code == 402
    assert challenge.headers[HEADER_FEE_VERSION] == "2"
    raw = raw_required(challenge)
    assert raw["extra"] == {"feeVersion": 2, "feeBps": 100}
    assert raw["platformFee"]["feeAmount"] == str(expected_fee)
    k402 = next(entry for entry in challenge.json()["accepts"] if entry.get("scheme") == "kaspa-utxo")
    offer = K402UtxoOffer.model_validate(
        {key: value for key, value in k402.items() if key in K402UtxoOffer.model_fields}
    )
    assert offer.fee_sompi == max((offer.total_sompi + 99) // 100, 20_000_000)
    required = PaymentRequired.from_header(challenge.headers[HEADER_PAYMENT_REQUIRED])
    assert (required.fee_version, required.fee_bps) == (2, 100)

    paid = await client.get(
        "/p/weather",
        headers={**fee_headers(header), HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)},
    )
    assert paid.status_code == 200, paid.text
    assert PaymentResponse.from_header(paid.headers[HEADER_PAYMENT_RESPONSE]).settled is True
    async with sessionmaker() as session:
        settlement = (
            await session.execute(select(Settlement).where(Settlement.payment_nonce == required.nonce))
        ).scalar_one()
    assert settlement.merchant_id == seed.merchant_id
    assert (settlement.fee_amount_sompi, settlement.merchant_amount_sompi) == (expected_fee, price - expected_fee)


async def test_v2_header_gets_a_100_bps_challenge_with_explicit_fee_fields(
    client: httpx.AsyncClient, seeded: Seed
) -> None:
    response = await client.get("/p/weather", headers=V2)
    assert response.status_code == 402
    assert response.headers[HEADER_FEE_VERSION] == "2"
    raw = raw_required(response)
    assert raw["extra"] == {"feeVersion": 2, "feeBps": 100}
    assert raw["platformFee"]["feeAmount"] == str(compute_fee_split(PRICE_SOMPI, fee_bps=100).fee_sompi)
    assert raw["platformFee"]["feeTo"] == TREASURY
    required = PaymentRequired.from_header(response.headers[HEADER_PAYMENT_REQUIRED])
    assert (required.fee_version, required.fee_bps) == (2, 100)
    body = response.json()
    v1_entry = next(entry for entry in body["accepts"] if entry.get("scheme") == "kaspa-exact-v1")
    assert v1_entry["extra"] == {"feeVersion": 2, "feeBps": 100}


async def test_unsupported_fee_version_is_400(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/p/weather", headers={HEADER_FEE_VERSION: "3"})
    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_fee_version"


async def test_v2_paid_retry_settles_at_100_bps(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine
) -> None:
    challenge = await client.get("/p/weather", headers=V2)
    required = PaymentRequired.from_header(challenge.headers[HEADER_PAYMENT_REQUIRED])
    paid = await client.get(
        "/p/weather", headers={**V2, HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)}
    )
    assert paid.status_code == 200, paid.text
    assert paid.headers[HEADER_FEE_VERSION] == "2"
    receipt = PaymentResponse.from_header(paid.headers[HEADER_PAYMENT_RESPONSE])
    assert receipt.txId == TX and receipt.settled is True
    assert required.fee_amount_sompi == compute_fee_split(PRICE_SOMPI, fee_bps=100).fee_sompi


async def test_stored_legacy_challenges_are_refused(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, redis: Any
) -> None:
    challenge = await client.get("/p/weather")
    required = PaymentRequired.from_header(challenge.headers[HEADER_PAYMENT_REQUIRED])
    key = nonce_key(required.nonce)
    stored = json.loads(await redis.get(key))
    legacy = stored["required"]
    legacy.pop("extra", None)
    legacy["platformFee"]["feeAmount"] = "30000000"
    await redis.set(key, json.dumps(stored))
    paid = await client.get("/p/weather", headers={HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)})
    assert paid.status_code == 402, paid.text
    assert stub_engine.calls == []

    k402 = next(entry for entry in challenge.json()["accepts"] if entry.get("scheme") == "kaspa-utxo")
    offer_key = k402_offer_key(k402["payment_id"])
    saved = json.loads(await redis.get(offer_key))
    offer = K402UtxoOffer.model_validate(saved["offer"])
    old = compute_fee_split(offer.total_sompi, fee_bps=X402_FEE_BPS_V1)
    saved["offer"]["amount_sompi"] = str(old.merchant_sompi)
    saved["offer"]["facilitator_fee"]["sompi"] = str(old.fee_sompi)
    await redis.set(offer_key, json.dumps(saved))
    refused = await client.get("/p/weather", headers={"X-K402-Payment": f"kaspa-utxo {TX} {offer.payment_id}"})
    assert refused.status_code == 402, refused.text
    assert refused.json()["error"] == "fee_rate_mismatch"


async def test_prepaid_deposit_quote_follows_the_fee_version(client: httpx.AsyncClient, seeded: Seed) -> None:
    body = {"slug": "weather", "payer_address": PAYER_ADDRESS, "amount_sompi": 10_000_000_000}
    v1 = await client.post("/v1/prepaid/deposits/quote", json=body)
    explicit_v1 = await client.post("/v1/prepaid/deposits/quote", json=body, headers={HEADER_FEE_VERSION: "1"})
    v2 = await client.post("/v1/prepaid/deposits/quote", json=body, headers=V2)
    assert v1.status_code == 201 and v2.status_code == 201, (v1.text, v2.text)
    assert v1.json()["required"]["platformFee"]["feeAmount"] == "100000000"
    assert explicit_v1.status_code == 201
    assert explicit_v1.json()["required"]["platformFee"]["feeAmount"] == "100000000"
    assert v2.json()["required"]["platformFee"]["feeAmount"] == "100000000"
    assert v2.json()["required"]["extra"] == {"feeVersion": 2, "feeBps": 100}


def test_mainnet_terms_must_be_fee_version_2(monkeypatch: pytest.MonkeyPatch) -> None:
    key = PrivateKey("0b" * 32)
    pay_to = key.to_address("mainnet").to_string()
    fee_to = PrivateKey("0c" * 32).to_address("mainnet").to_string()
    # Mainnet-strict start-up checks are covered elsewhere; this test is only about the fee-version rule.
    monkeypatch.setattr(schemas, "validate_kaspa_address", lambda value, *_args, **_kwargs: value)
    base = {
        "network": "kaspa:mainnet",
        "amount": str(PRICE_SOMPI),
        "payTo": pay_to,
        "nonce": "a" * 32,
        "expiresAt": "2030-01-01T00:00:00Z",
    }
    legacy = {**base, "platformFee": {"feeTo": fee_to, "feeAmount": "30000000"}}
    with pytest.raises(ValueError, match="fee version 2 only"):
        PaymentRequired.model_validate(legacy)
    v2 = {
        **base,
        "platformFee": {"feeTo": fee_to, "feeAmount": "20000000"},
        "extra": {"feeVersion": 2, "feeBps": 100},
    }
    assert PaymentRequired.model_validate(v2).fee_bps == 100

    settings = get_settings()
    mainnet = settings.model_copy(update={"kaspa_network": "kaspa:mainnet", "kasgate_treasury_address": fee_to})
    monkeypatch.setattr(schemas, "get_settings", lambda: mainnet)
    for price, expected in ((1_000_000_000, 20_000_000), (3_000_000_001, 30_000_001)):
        terms = PaymentRequired.for_endpoint(price, pay_to, "a" * 32, PaymentRequired.model_validate(v2).expiresAt)
        assert (terms.fee_version, terms.fee_bps, terms.fee_amount_sompi) == (2, 100, expected)
        assert terms.merchant_amount_sompi == price - expected
    relay = PaymentRequired.for_endpoint(
        10_000_000_000, pay_to, "a" * 32, PaymentRequired.model_validate(v2).expiresAt, fee_bps=fees.KASRELAY_FEE_BPS
    )
    assert (relay.fee_bps, relay.fee_amount_sompi) == (150, 150_000_000)


async def test_public_fee_schedule(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/fees")
    assert response.status_code == 200
    data = response.json()
    assert data["pay"]["default_fee_bps"] == 75
    assert data["pay"]["direct_l1_min_sompi"] == 2_667_000_000
    assert data["gatekeeper_402"]["v2_fee_bps"] == 100
    assert data["gatekeeper_402"]["v1_fallback_fee_bps"] is None
    assert data["gatekeeper_402"]["v1_fallback_retirement_target"] is None
    assert data["gatekeeper_402"]["direct_l1_min_sompi"] == 2_000_000_000
    assert data["gatekeeper_402"]["min_fee_sompi"] == 20_000_000
    assert data["min_vault_close_sompi"] == 41_000_000
    assert data["kasrelay"] == {
        "fee_bps": 150,
        "min_fee_sompi": 20_000_000,
        "direct_l1_min_sompi": 2_000_000_000,
        "status": "active",
    }
    assert data["network_fee"] == "pass_through_at_cost"
    assert data["swap_spread"] == "itemized_separately"


async def test_directory_and_public_docs_advertise_v2(client: httpx.AsyncClient, seeded: Seed) -> None:
    directory = await client.get("/v1/directory")
    assert directory.status_code == 200
    assert directory.json()["platform_fee_bps"] == 100
    docs = await client.get("/llms.txt")
    assert docs.status_code == 200
    assert "98.5" not in docs.text
