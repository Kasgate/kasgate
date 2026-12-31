"""kasgate-private-402-v1 HD-derived seller receive addresses (Phase 4A PR 3, testnet-10).

Fixture keys only: XPUB and its addresses are the contract's public test vector (throwaway mnemonic, no seed here).
"""

import asyncio
import hashlib
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from kaspa import Address, PrivateKey
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
import app.private_hd as private_hd
from app.channels import VerifiedOpen
from app.channels.params import merchant_xonly_pubkey
from app.config import get_settings
from app.kaspa_engine import PaymentVerificationError, VerifiedPayment, check_k402_outputs
from app.models import PRIVATE_HD_INDEX_MAX, Channel, Endpoint, Settlement
from app.private_hd import (
    DerivedAddress,
    PrivateAddressesExhausted,
    PrivateAddressesUnavailable,
    allocate_derived_address,
    channel_binding_key,
    check_index,
    derive_receive_address,
)
from app.proxy import _private_binding_error, exact_offer_key, k402_offer_key, nonce_key
from app.schemas import (
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_SIGNATURE,
    K402UtxoOffer,
    PaymentRequired,
    PaymentRequiredEnvelope,
)
from app.x402_v2 import payment_requirements_hash
from tests.channel_open_support import signed as signed_open
from tests.conftest import (
    MERCHANT_ADDRESS,
    PRICE_SOMPI,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    bearer,
    make_signature_header,
    seed_endpoint,
)
from tests.exact_v2_support import ExactPaymentSpec, Funding, build_payment
from tests.test_channel_gateway import BUYER, BUYER_SECRET, CAPACITY, OPEN_DAA
from tests.test_k402 import _outputs, build_tx, make_offer
from tests.test_kaspa_engine import (
    MERCHANT_KEY,
    address_of,
    build_required,
    expect_error,
    fee_address,
    make_engine,
    signature_for,
    signed_transaction,
    standard_outputs,
)
from tests.test_prepaid import add_endpoint, fund, prepaid_call
from tests.test_private402 import METADATA, XPUB, b58check, endpoint_body, make_private, xpub_payload, xpub_variant

EXACT_PAYER = PrivateKey("03" * 32)

INDEX = "X-KasGate-Private-Index"
VECTOR = {
    0: (
        "kaspatest:qrrg3turpmj0a07puu2aetykrlrrucayl6a688v48fc08frjxce0qzyrpq8xr",
        "c688af830ee4febfc1e715dcac961fc63e63a4febba39d953a70f3a4723632f0",
    ),
    1: (
        "kaspatest:qzrx3r2u9dyku4wssn6h8fhcv30y8s643eqswls5tx9ecqrv8tklx6tcvk70j",
        "86688d5c2b496e55d084f573a6f8645e43c3558e41077e14598b9c006c3aedf3",
    ),
    5: (
        "kaspatest:qry2f497udu7useszv69snh3g8x2uahhxd9n9rzeh4gprusaj2f67r4hpefzw",
        "c8a4d4bee379ee43301334584ef141ccae76f7334b328c59bd5011f21d9293af",
    ),
}
ADDR0, XONLY0 = VECTOR[0]
ADDR1, XONLY1 = VECTOR[1]
TX = "cd" * 32
# Another seller account (the secp256k1 point 2G), never saved by weather.
THIRD_ACCOUNT_XPUB = xpub_variant(
    key=bytes.fromhex("02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5")
)


def fingerprint_alias(xpub: str = XPUB) -> str:
    """The same account key with its parent fingerprint (payload bytes 5..8) changed to deadbeef and a new checksum.
    Derivation ignores the fingerprint, so the alias derives the same addresses."""
    payload = bytearray(xpub_payload())
    if xpub != XPUB:
        number = 0
        for char in xpub:
            number = number * 58 + "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz".index(char)
        payload = bytearray(number.to_bytes(82, "big")[:78])
    payload[5:9] = bytes.fromhex("deadbeef")
    return b58check(bytes(payload))


# The vector's chain code and path with another public key (the secp256k1 generator): a different seller account.
OTHER_ACCOUNT_XPUB = xpub_variant(
    key=bytes.fromhex("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")
)


@pytest.fixture
async def private_shop(sessionmaker: async_sessionmaker[AsyncSession]) -> Seed:
    """ "weather" (20 KAS, on-chain, private: derived addresses) and "cheap" (prepaid_only, private: none)."""
    seed = await seed_endpoint(sessionmaker)
    await add_endpoint(sessionmaker, seed.merchant_id, "cheap")
    await make_private(sessionmaker, "weather")
    await make_private(sessionmaker, "cheap")
    return seed


async def next_index(maker: async_sessionmaker[AsyncSession], slug: str = "weather") -> int:
    async with maker() as session:
        return int(
            (await session.execute(select(Endpoint.private_hd_next_index).where(Endpoint.slug == slug))).scalar_one()
        )


async def set_next_index(maker: async_sessionmaker[AsyncSession], value: int, slug: str = "weather") -> None:
    async with maker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == slug).values(private_hd_next_index=value))
        await session.commit()


async def settlement_rows(maker: async_sessionmaker[AsyncSession]) -> list[Settlement]:
    async with maker() as session:
        return list((await session.execute(select(Settlement).order_by(Settlement.created_at))).scalars())


async def challenge(client: httpx.AsyncClient, slug: str = "weather") -> tuple[httpx.Response, PaymentRequired]:
    response = await client.get(f"/p/{slug}")
    assert response.status_code == 402, response.text
    return response, PaymentRequired.from_header(response.headers[HEADER_PAYMENT_REQUIRED])


def signed(required: PaymentRequired) -> dict[str, str]:
    return {HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)}


# ---------------------------------------------------------------- derivation (kaspa 2.1.0) and the public vector


@pytest.mark.parametrize("index", sorted(VECTOR))
def test_derivation_matches_the_public_vector(index: int) -> None:
    address, xonly = VECTOR[index]
    derived = derive_receive_address(XPUB, index)
    assert derived == DerivedAddress(index=index, address=address, xonly_pubkey=xonly)
    # The channel merchant key is exactly the x-only key inside the derived P2PK address.
    assert merchant_xonly_pubkey(address).hex() == xonly
    assert str(Address(address).version) == "PubKey"


def test_the_ktub_form_of_the_vector_derives_the_same_addresses() -> None:
    ktub = xpub_variant(version="0390a241")
    assert ktub.startswith("ktub")
    assert derive_receive_address(ktub, 0).address == ADDR0
    assert derive_receive_address(ktub, 1).xonly_pubkey == XONLY1


@pytest.mark.parametrize("index", [-1, 2**31, True, 1.5, "1", None])
def test_index_is_a_strict_integer_in_range(index: Any) -> None:
    with pytest.raises(ValueError):
        check_index(index)
    with pytest.raises(ValueError):
        derive_receive_address(XPUB, index)


def test_the_last_index_derives() -> None:
    derived = derive_receive_address(XPUB, PRIVATE_HD_INDEX_MAX)
    assert derived.index == 2**31 - 1 and derived.address.startswith("kaspatest:")


def test_derivation_refuses_a_non_account_key_and_mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(PrivateAddressesUnavailable):
        derive_receive_address(xpub_variant(depth=4), 0)
    with pytest.raises(PrivateAddressesUnavailable):
        derive_receive_address(xpub_variant(child=0x80000001), 0)
    monkeypatch.setattr(get_settings(), "kaspa_network", "kaspa:mainnet")
    with pytest.raises(PrivateAddressesUnavailable):
        derive_receive_address(XPUB, 0)


def test_derived_address_records_round_trip_strictly() -> None:
    derived = derive_receive_address(XPUB, 1)
    assert DerivedAddress.from_record(json.loads(json.dumps(derived.record()))) == derived
    for bad in (
        {**derived.record(), "index": True},
        {**derived.record(), "index": 2**31},
        {**derived.record(), "address": MERCHANT_ADDRESS.replace("kaspatest:", "kaspa:")},
        {**derived.record(), "xonlyPubkey": XONLY1.upper()},
        {**derived.record(), "extra": 1},
        [derived.record()],
    ):
        with pytest.raises(ValueError):
            DerivedAddress.from_record(bad)


# ---------------------------------------------------------------- merchant API: the prepaid-only limit is lifted


async def test_a_private_endpoint_no_longer_has_to_be_prepaid_only(
    client: httpx.AsyncClient, private_shop: Seed
) -> None:
    response = await client.post(
        "/v1/endpoints",
        json=endpoint_body(prepaid_only=False, price_sompi=100_000_000, private_hd_xpub=OTHER_ACCOUNT_XPUB),
        headers=bearer(private_shop.api_key),
    )
    assert response.status_code == 201, response.text
    assert response.json()["private_402_enabled"] is True and response.json()["prepaid_only"] is False


# ---------------------------------------------------------------- per-session payTo


async def test_each_402_pays_the_next_derived_address_on_every_binding(
    client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    for index, (address, _xonly) in ((0, VECTOR[0]), (1, VECTOR[1])):
        response, required = await challenge(client)
        assert required.payTo == address
        envelope = PaymentRequiredEnvelope.from_header(response.headers[HEADER_PAYMENT_REQUIRED])
        assert {entry.payTo for entry in envelope.accepts} == {address}
        private402 = envelope.private402()
        assert private402 is not None and private402.model_dump() == METADATA
        assert envelope.wire()["extensions"]["kasgate"] == {"private402": METADATA}
        assert "payment-identifier" in envelope.wire()["extensions"]
        body = response.json()
        assert body["extensions"]["kasgate"]["private402"] == METADATA
        pay_tos = {entry.get("payTo", entry.get("pay_to")) for entry in body["accepts"]}
        assert pay_tos == {address}
        assert MERCHANT_ADDRESS not in response.text
        record = json.loads(await redis.get(nonce_key(required.nonce)))
        assert record["privateHd"] == {"index": index, "address": address, "xonlyPubkey": VECTOR[index][1]}
        k402 = next(entry for entry in body["accepts"] if entry.get("scheme") == "kaspa-utxo")
        k402_record = json.loads(await redis.get(k402_offer_key(k402["payment_id"])))
        assert k402_record["privateHd"]["index"] == index
    assert await next_index(sessionmaker) == 2


async def test_a_non_private_402_is_unchanged(client: httpx.AsyncClient, seeded: Seed, redis: Any) -> None:
    response, required = await challenge(client)
    assert required.payTo == MERCHANT_ADDRESS
    envelope = PaymentRequiredEnvelope.from_header(response.headers[HEADER_PAYMENT_REQUIRED])
    assert envelope.private402() is None
    assert set(envelope.wire()["extensions"]) == {"payment-identifier", "bazaar"}
    assert set(response.json()["extensions"]) == {"bazaar"}
    assert "privateHd" not in json.loads(await redis.get(nonce_key(required.nonce)))


async def test_quote_allocates_a_derived_address_like_a_402(
    client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], redis: Any
) -> None:
    response = await client.get("/v1/quote/weather")
    assert response.status_code == 200, response.text
    assert response.json()["payTo"] == ADDR0
    record = json.loads(await redis.get(nonce_key(response.json()["nonce"])))
    assert record["privateHd"]["index"] == 0
    _, required = await challenge(client)
    assert required.payTo == ADDR1
    assert await next_index(sessionmaker) == 2


async def test_concurrent_allocations_never_share_an_index(
    private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with sessionmaker() as session:
        endpoint_id = (await session.execute(select(Endpoint.id).where(Endpoint.slug == "weather"))).scalar_one()

    # Each allocation runs in its own session, as each request does: one asyncpg connection cannot run 40 at once.
    async def allocate_once() -> DerivedAddress:
        async with sessionmaker() as own:
            endpoint = (await own.execute(select(Endpoint).where(Endpoint.id == endpoint_id))).scalar_one()
            return await allocate_derived_address(endpoint)

    results = await asyncio.gather(*(allocate_once() for _ in range(40)))
    assert sorted(result.index for result in results) == list(range(40))
    assert len({result.address for result in results}) == 40
    assert all(result == derive_receive_address(XPUB, result.index) for result in results)
    assert await next_index(sessionmaker) == 40


async def test_concurrent_402s_get_distinct_addresses(
    client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    responses = await asyncio.gather(*(client.get("/p/weather") for _ in range(15)))
    pay_tos = [PaymentRequired.from_header(r.headers[HEADER_PAYMENT_REQUIRED]).payTo for r in responses]
    assert sorted(pay_tos) == sorted(derive_receive_address(XPUB, i).address for i in range(15))
    assert await next_index(sessionmaker) == 15


async def test_exhaustion_is_503_and_never_wraps(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    app: FastAPI,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "weather").values(channels_enabled=True))
        await session.commit()
    await set_next_index(sessionmaker, PRIVATE_HD_INDEX_MAX)
    _, required = await challenge(client)
    assert required.payTo == derive_receive_address(XPUB, PRIVATE_HD_INDEX_MAX).address
    assert await next_index(sessionmaker) == PRIVATE_HD_INDEX_MAX + 1
    for response in (
        await client.get("/p/weather"),
        await client.get("/v1/quote/weather"),
    ):
        assert response.status_code == 503, response.text
        assert response.json()["error"] == "private_addresses_exhausted"
        assert HEADER_PAYMENT_REQUIRED not in response.headers
        assert response.headers["retry-after"]
    assert await next_index(sessionmaker) == PRIVATE_HD_INDEX_MAX + 1
    async with sessionmaker() as session:
        endpoint = (await session.execute(select(Endpoint).where(Endpoint.slug == "weather"))).scalar_one()
        with pytest.raises(PrivateAddressesExhausted):
            await allocate_derived_address(endpoint)


async def test_prepaid_only_private_endpoints_get_no_derived_addresses(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    app: FastAPI,
    override_settings: SettingsOverride,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "cheap").values(channels_enabled=True))
        await session.commit()
    unpaid = await client.get("/p/cheap")
    assert unpaid.status_code == 402
    assert HEADER_PAYMENT_REQUIRED not in unpaid.headers
    assert unpaid.json()["extensions"]["kasgate"]["private402"] == METADATA
    assert [entry["payTo"] for entry in unpaid.json()["accepts"]] == [MERCHANT_ADDRESS]
    quote = await client.get("/v1/quote/cheap")
    assert quote.status_code == 402 and ADDR0 not in quote.text
    params = await client.get("/v1/channels/params", params={"slug": "cheap"})
    assert params.status_code == 404 and params.json()["error"] == "channels_disabled"
    await fund(client)
    paid = await prepaid_call(client, slug="cheap")
    assert paid.status_code == 200, paid.text
    assert upstream.requests[-1].headers.get_list(INDEX) == []
    assert await next_index(sessionmaker, "cheap") == 0


# ---------------------------------------------------------------- settlement: output 0 must be the bound address


async def test_paid_call_forwards_the_index_and_settles_to_the_derived_address(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    stub_engine: StubEngine,
) -> None:
    await challenge(client)  # burns index 0: gaps are allowed
    _, required = await challenge(client)
    assert required.payTo == ADDR1
    headers = {HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce), INDEX: "999"}
    response = await client.get("/p/weather", headers=headers)
    assert response.status_code == 200, response.text
    assert stub_engine.calls == [TX]
    assert upstream.requests[-1].headers.get_list(INDEX) == ["1"]
    (row,) = await settlement_rows(sessionmaker)
    assert (row.merchant_address, row.private_hd_index) == (ADDR1, 1)
    assert row.treasury_address == required.platformFee.feeTo == get_settings().kasgate_treasury_address
    assert row.fee_amount_sompi == required.fee_amount_sompi


async def test_redelivery_forwards_the_same_index(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
) -> None:
    _, required = await challenge(client)
    headers = {HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)}
    upstream.handler = lambda _request: httpx.Response(503, text="busy")
    assert (await client.get("/p/weather", headers=headers)).status_code == 503
    upstream.handler = None
    assert (await client.get("/p/weather", headers=headers)).status_code == 200
    assert [request.headers.get_list(INDEX) for request in upstream.requests] == [["0"], ["0"]]


@pytest.mark.parametrize("tamper", ["static_pay_to", "no_binding", "other_index_address"])
async def test_a_nonce_not_paying_its_bound_address_is_never_settled(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    stub_engine: StubEngine,
    redis: Any,
    tamper: str,
) -> None:
    _, required = await challenge(client)
    key = nonce_key(required.nonce)
    record = json.loads(await redis.get(key))
    if tamper == "static_pay_to":
        record["required"]["payTo"] = MERCHANT_ADDRESS
    elif tamper == "no_binding":
        del record["privateHd"]
    else:
        record["privateHd"] = derive_receive_address(XPUB, 7).record()
    await redis.set(key, json.dumps(record))
    response = await client.get("/p/weather", headers=signed(required))
    assert response.status_code == 402, response.text
    assert response.json()["error"] == "payment_expired"
    assert stub_engine.verify_calls == [] and stub_engine.calls == []
    assert upstream.requests == []
    assert await settlement_rows(sessionmaker) == []


async def test_a_challenge_minted_before_private_402_is_refused_after_enabling(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    await seed_endpoint(sessionmaker)
    _, required = await challenge(client)
    assert required.payTo == MERCHANT_ADDRESS
    await make_private(sessionmaker, "weather")
    response = await client.get("/p/weather", headers=signed(required))
    assert response.status_code == 402 and response.json()["error"] == "payment_expired"
    assert PaymentRequired.from_header(response.headers[HEADER_PAYMENT_REQUIRED]).payTo == ADDR0
    assert stub_engine.calls == [] and upstream.requests == []


async def test_k402_payment_is_bound_to_the_offer_address(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    stub_engine: StubEngine,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def verify_k402(tx_id: str, offer: K402UtxoOffer) -> VerifiedPayment:
        seen.append(offer.pay_to)
        return VerifiedPayment(
            tx_id=tx_id,
            payer_address=None,
            total_sompi=offer.total_sompi,
            merchant_sompi=offer.merchant_sompi,
            fee_sompi=offer.fee_sompi,
        )

    monkeypatch.setattr(stub_engine, "verify_k402", verify_k402, raising=False)
    tampered, _ = await challenge(client)
    bad = next(entry for entry in tampered.json()["accepts"] if entry.get("scheme") == "kaspa-utxo")
    record = json.loads(await redis.get(k402_offer_key(bad["payment_id"])))
    record["privateHd"] = derive_receive_address(XPUB, 9).record()
    await redis.set(k402_offer_key(bad["payment_id"]), json.dumps(record))
    refused_header = f"kaspa-utxo {'ef' * 32} {bad['payment_id']}"
    refused = await client.get("/p/weather", headers={HEADER_K402_PAYMENT: refused_header})
    assert refused.status_code == 402 and refused.json()["error"] == "payment_expired"
    assert seen == [] and upstream.requests == []

    response, _ = await challenge(client)
    offer = next(entry for entry in response.json()["accepts"] if entry.get("scheme") == "kaspa-utxo")
    assert offer["pay_to"] == derive_receive_address(XPUB, 2).address  # 0: tampered 402, 1: its refusal 402
    paid = await client.get("/p/weather", headers={HEADER_K402_PAYMENT: f"kaspa-utxo {TX} {offer['payment_id']}"})
    assert paid.status_code == 200, paid.text
    assert seen == [offer["pay_to"]]
    assert upstream.requests[-1].headers.get_list(INDEX) == ["2"]
    (row,) = await settlement_rows(sessionmaker)
    assert (row.merchant_address, row.private_hd_index) == (offer["pay_to"], 2)


def test_binding_rule_for_every_offer_kind() -> None:
    private = Endpoint(private_402_enabled=True, prepaid_only=False)
    plain = Endpoint(private_402_enabled=False, prepaid_only=False)
    bound = derive_receive_address(XPUB, 3)
    assert _private_binding_error(private, bound, bound.address) is None
    assert _private_binding_error(private, bound, MERCHANT_ADDRESS) is not None
    assert _private_binding_error(private, None, MERCHANT_ADDRESS) is not None
    assert _private_binding_error(plain, None, MERCHANT_ADDRESS) is None
    # An offer bound while the endpoint was private still pays the seller's derived address after disabling.
    assert _private_binding_error(plain, bound, bound.address) is None


async def test_real_engine_rejects_output_0_paying_the_static_address() -> None:
    required = build_required().model_copy(update={"payTo": ADDR0})
    wrong = signed_transaction(
        [
            (address_of(MERCHANT_KEY), required.merchant_amount_sompi),
            (fee_address(required), required.fee_amount_sompi),
            (Address(ADDR1), 1_000_000_000 - 100_000),
        ]
    )
    engine, node = make_engine()
    await expect_error(engine, signature_for(wrong), required, "invalid_fee_split")
    assert node.submitted == []
    right = signed_transaction(standard_outputs(required))
    verified = await engine.verify_and_submit(signature_for(right), required)
    assert verified.merchant_sompi == required.merchant_amount_sompi
    assert verified.fee_sompi == required.fee_amount_sompi


def test_k402_check_rejects_output_0_paying_the_static_address() -> None:
    offer = make_offer(pay_to=ADDR0)
    wrong = build_tx([(MERCHANT_ADDRESS, offer.merchant_sompi), (offer.facilitator_fee.to, offer.fee_sompi)])
    with pytest.raises(PaymentVerificationError) as info:
        check_k402_outputs(wrong.id, _outputs(wrong), offer, 20_000_000)
    assert info.value.code == "invalid_fee_split"
    right = build_tx([(ADDR0, offer.merchant_sompi), (offer.facilitator_fee.to, offer.fee_sompi)])
    assert check_k402_outputs(right.id, _outputs(right), offer, 20_000_000).merchant_sompi == offer.merchant_sompi


# ---------------------------------------------------------------- item 6: a seller's own 402 is relayed unchanged


async def test_a_sellers_402_after_payment_is_relayed_byte_for_byte(
    client: httpx.AsyncClient, private_shop: Seed, upstream: Upstream
) -> None:
    seller_body = b'{"error":"payment_expired","note":"from the seller"}'
    upstream.handler = lambda _request: httpx.Response(
        402, content=seller_body, headers={"Content-Type": "application/json"}
    )
    gateway_402, required = await challenge(client)
    assert gateway_402.json()["extensions"]["kasgate"]["private402"] == METADATA
    response = await client.get("/p/weather", headers=signed(required))
    assert response.status_code == 402
    assert response.content == seller_body
    assert "extensions" not in response.json()


async def test_a_sellers_402_on_a_prepaid_private_call_is_relayed_byte_for_byte(
    client: httpx.AsyncClient, private_shop: Seed, upstream: Upstream
) -> None:
    seller_body = b'{"error":"payment_required"}'
    upstream.handler = lambda _request: httpx.Response(402, content=seller_body)
    await fund(client)
    response = await prepaid_call(client, slug="cheap")
    assert response.status_code == 402
    assert response.content == seller_body


# ---------------------------------------------------------------- per-channel merchant key


@pytest.fixture
async def private_channels(
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    app: FastAPI,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "weather").values(channels_enabled=True))
        await session.commit()
    opened: list[Any] = []

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        opened.append(params)
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=params.merchant_pubkey,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    return opened


def open_body(merchant_pubkey: str | None, funding: str = "aa") -> dict[str, Any]:
    body: dict[str, Any] = {
        "slug": "weather",
        "funding_txid": funding * 32,
        "output_index": 0,
        "buyer_pubkey": BUYER,
        "capacity_sompi": CAPACITY,
    }
    if merchant_pubkey is not None:
        body["merchant_pubkey"] = merchant_pubkey
    return signed_open(body, BUYER_SECRET)


async def test_private_endpoints_take_no_channels_until_the_sdks_send_merchant_pubkey(
    client: httpx.AsyncClient,
    private_channels: list[Any],
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    """PR 3 review item 2: channels stay off on private endpoints, as on main, so no buyer funds a covenant that
    POST /v1/channels would then refuse. No index is spent."""
    offer = await client.get("/p/weather")
    assert offer.status_code == 402
    assert not any(entry.get("scheme") == "kasgate-channel-v1" for entry in offer.json()["accepts"])
    before = await next_index(sessionmaker)
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert (params.status_code, params.json()["error"]) == (404, "channels_disabled")
    opened = await client.post("/v1/channels", json=open_body(XONLY0))
    assert (opened.status_code, opened.json()["error"]) == (404, "channels_disabled")
    assert await next_index(sessionmaker) == before
    assert private_channels == []
    assert await redis.keys(f"{channel_binding_key('weather', '')}*") == []
    async with sessionmaker() as session:
        assert list((await session.execute(select(Channel))).scalars()) == []


async def test_a_prepaid_only_private_endpoint_takes_no_channels(
    client: httpx.AsyncClient, private_channels: list[Any], sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "cheap").values(channels_enabled=True))
        await session.commit()
    params = await client.get("/v1/channels/params", params={"slug": "cheap"})
    assert (params.status_code, params.json()["error"]) == (404, "channels_disabled")


async def test_non_private_open_checks_an_echoed_merchant_pubkey(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    app: FastAPI,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_settings(channels_enabled="true")
    app.state.channel_lookup = object()
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "weather").values(channels_enabled=True))
        await session.commit()
    static = merchant_xonly_pubkey(MERCHANT_ADDRESS).hex()

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=params.merchant_pubkey,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.json()["merchant_pubkey"] == static and "cache-control" not in params.headers
    mismatch = await client.post("/v1/channels", json=open_body(XONLY0))
    assert (mismatch.status_code, mismatch.json()["error"]) == (422, "merchant_pubkey_mismatch")
    assert (await client.post("/v1/channels", json=open_body(static))).status_code == 201
    assert (await client.post("/v1/channels", json=open_body(None, funding="bb"))).status_code == 201
    async with sessionmaker() as session:
        indexes = list((await session.execute(select(Channel.private_hd_index))).scalars())
    assert indexes == [None, None]


async def test_buyer_sig_is_checked_over_the_sent_merchant_pubkey_before_the_derived_key_is_resolved(
    client: httpx.AsyncClient,
    private_channels: list[Any],
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Channel red-team finding 1, 01's condition: on a Private 402 endpoint (channels forced on here; they are off
    on main) buyer_sig is verified over merchant_pubkey exactly as sent before the params binding is looked up."""
    monkeypatch.setattr(channel_gateway, "channels_accepted_on", lambda endpoint: True)
    lookups: list[str] = []
    real_load = channel_gateway.load_channel_binding

    async def spy(redis: Any, slug: str, merchant_pubkey: str) -> Any:
        lookups.append(merchant_pubkey)
        return await real_load(redis, slug, merchant_pubkey)

    monkeypatch.setattr(channel_gateway, "load_channel_binding", spy)
    params = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert params.status_code == 200, params.text
    derived = params.json()["merchant_pubkey"]
    unsigned_key = open_body(None) | {"merchant_pubkey": derived}  # signed over the EMPTY 8th line
    response = await client.post("/v1/channels", json=unsigned_key)
    assert (response.status_code, response.json()["error"]) == (422, "channel_open_signature_invalid")
    assert lookups == []
    response = await client.post("/v1/channels", json=open_body(derived))
    assert response.status_code == 201, response.text
    assert lookups == [derived]
    async with sessionmaker() as session:
        row = (await session.execute(select(Channel))).scalar_one()
    assert (row.merchant_pubkey, row.private_hd_index) == (derived, 0)


# ---------------------------------------------------------------- PR 3 review: items 1, 3, 4, 5, 6, 7


async def test_a_database_failure_during_allocation_is_503_service_unavailable(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(session: Any, endpoint_id: Any) -> None:
        raise OperationalError("UPDATE endpoints", {}, Exception("connection lost"))

    monkeypatch.setattr(private_hd, "_take_index", broken)
    for response in (await client.get("/p/weather"), await client.get("/v1/quote/weather")):
        assert response.status_code == 503, response.text
        assert response.json()["error"] == "service_unavailable"
        assert HEADER_PAYMENT_REQUIRED not in response.headers
    assert await next_index(sessionmaker) == 0


async def test_an_unbound_k402_payment_to_the_static_address_is_honoured_after_enabling(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    stub_engine: StubEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def verify_k402(tx_id: str, offer: K402UtxoOffer) -> VerifiedPayment:
        return VerifiedPayment(
            tx_id=tx_id,
            payer_address=None,
            total_sompi=offer.total_sompi,
            merchant_sompi=offer.merchant_sompi,
            fee_sompi=offer.fee_sompi,
        )

    monkeypatch.setattr(stub_engine, "verify_k402", verify_k402, raising=False)
    await seed_endpoint(sessionmaker)
    before = await client.get("/p/weather")
    offer = next(entry for entry in before.json()["accepts"] if entry.get("scheme") == "kaspa-utxo")
    assert offer["pay_to"] == MERCHANT_ADDRESS
    _, required = await challenge(client)
    await make_private(sessionmaker, "weather")

    paid = await client.get("/p/weather", headers={HEADER_K402_PAYMENT: f"kaspa-utxo {TX} {offer['payment_id']}"})
    assert paid.status_code == 200, paid.text
    (row,) = await settlement_rows(sessionmaker)
    assert (row.merchant_address, row.private_hd_index) == (MERCHANT_ADDRESS, None)
    assert INDEX.lower() not in {k.lower() for k in upstream.requests[-1].headers}

    # v1 offers minted before enabling are still refused before submit: nothing was broadcast there.
    refused = await client.get(
        "/p/weather", headers={HEADER_PAYMENT_SIGNATURE: make_signature_header("ce" * 32, required.nonce)}
    )
    assert refused.status_code == 402 and refused.json()["error"] == "payment_expired"
    assert len(await settlement_rows(sessionmaker)) == 1


async def _exact_built(requirement: Any, payment_identifier: str, funding_tx: str) -> Any:
    spec = ExactPaymentSpec(
        requirement=requirement,
        url="http://gateway.test/p/weather",
        method="GET",
        body=None,
        payment_identifier=payment_identifier,
        fundings=[Funding(amount=PRICE_SOMPI + 500_000_000, key=EXACT_PAYER, tx_id=funding_tx)],
    )
    return build_payment(spec)


async def test_an_exact_v2_payment_settles_to_the_derived_address_and_consumes_its_offer(
    client: httpx.AsyncClient,
    private_shop: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    redis: Any,
) -> None:
    response = await client.get("/p/weather")
    requirement = PaymentRequiredEnvelope.from_header(response.headers[HEADER_PAYMENT_REQUIRED]).exact_v2()
    assert requirement is not None and requirement.payTo == ADDR0
    key = exact_offer_key("weather", payment_requirements_hash(requirement))
    assert await redis.get(key) is not None

    built = await _exact_built(requirement, "pay_0123456789abcdef0001", "70" * 32)
    paid = await client.get("/p/weather", headers={HEADER_PAYMENT_SIGNATURE: built.header()})
    assert paid.status_code == 200, paid.text
    assert upstream.requests[-1].headers.get_list(INDEX) == ["0"]
    (row,) = await settlement_rows(sessionmaker)
    assert (row.merchant_address, row.private_hd_index, row.payment_scheme) == (ADDR0, 0, "kaspa-exact-v2")
    assert await redis.get(key) is None  # consumed: the derived address is paid at most once

    again = await _exact_built(requirement, "pay_0123456789abcdef0002", "71" * 32)
    repeat = await client.get("/p/weather", headers={HEADER_PAYMENT_SIGNATURE: again.header()})
    assert repeat.status_code == 402, repeat.text
    assert len(await settlement_rows(sessionmaker)) == 1


async def test_a_duplicate_xpub_is_rejected_in_either_form_and_after_deletion(
    client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth = bearer(private_shop.api_key)
    ktub = xpub_variant(version="0390a241")
    for xpub in (XPUB, ktub, fingerprint_alias()):
        dup = await client.post(
            "/v1/endpoints",
            json=endpoint_body(private_hd_xpub=xpub, prepaid_only=False, price_sompi=100_000_000),
            headers=auth,
        )
        assert (dup.status_code, dup.json()["error"]) == (422, "private_hd_xpub_invalid"), dup.text
    ok = await client.post(
        "/v1/endpoints",
        json=endpoint_body(private_hd_xpub=OTHER_ACCOUNT_XPUB, prepaid_only=False, price_sompi=100_000_000),
        headers=auth,
    )
    assert ok.status_code == 201, ok.text
    other_id = ok.json()["id"]
    moved = await client.patch(f"/v1/endpoints/{other_id}", json={"private_hd_xpub": fingerprint_alias()}, headers=auth)
    assert (moved.status_code, moved.json()["error"]) == (422, "private_hd_xpub_invalid"), moved.text

    # A deleted endpoint keeps its xpub reserved.
    async with sessionmaker() as session:
        weather_id = (await session.execute(select(Endpoint.id).where(Endpoint.slug == "weather"))).scalar_one()
    assert (await client.delete(f"/v1/endpoints/{weather_id}", headers=auth)).status_code == 204
    again = await client.post(
        "/v1/endpoints",
        json=endpoint_body(private_hd_xpub=fingerprint_alias(), prepaid_only=False, price_sompi=100_000_000),
        headers=auth,
    )
    assert (again.status_code, again.json()["error"]) == (422, "private_hd_xpub_invalid"), again.text


async def test_changing_the_xpub_keeps_the_index(
    client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    auth = bearer(private_shop.api_key)
    await challenge(client)
    await challenge(client)
    assert await next_index(sessionmaker) == 2
    async with sessionmaker() as session:
        weather_id = (await session.execute(select(Endpoint.id).where(Endpoint.slug == "weather"))).scalar_one()
    same = await client.patch(
        f"/v1/endpoints/{weather_id}", json={"private_hd_xpub": xpub_variant(version="0390a241")}, headers=auth
    )
    assert same.status_code == 200, same.text
    assert await next_index(sessionmaker) == 2  # same account key in its ktub form
    changed = await client.patch(
        f"/v1/endpoints/{weather_id}", json={"private_hd_xpub": OTHER_ACCOUNT_XPUB}, headers=auth
    )
    assert changed.status_code == 200, changed.text
    assert await next_index(sessionmaker) == 2  # never reset: the endpoint continues from its high-water index
    _, required = await challenge(client)
    assert required.payTo == derive_receive_address(OTHER_ACCOUNT_XPUB, 2).address


async def _weather_id(maker: async_sessionmaker[AsyncSession]) -> str:
    async with maker() as session:
        return str((await session.execute(select(Endpoint.id).where(Endpoint.slug == "weather"))).scalar_one())


@pytest.mark.parametrize("returning", [XPUB, fingerprint_alias()], ids=["same", "fingerprint-alias"])
async def test_clearing_and_resetting_the_xpub_continues_the_index(
    returning: str, client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """(a) PATCH private_hd_xpub null, then the same xpub again: the index continues, no address is reused."""
    auth = bearer(private_shop.api_key)
    # The "cheap" fixture shares weather's xpub; give it its own so only weather ever held XPUB.
    await make_private(sessionmaker, "cheap", private_hd_xpub=THIRD_ACCOUNT_XPUB)
    await challenge(client)
    await challenge(client)
    weather_id = await _weather_id(sessionmaker)
    cleared = await client.patch(
        f"/v1/endpoints/{weather_id}", json={"private_402_enabled": False, "private_hd_xpub": None}, headers=auth
    )
    assert cleared.status_code == 200, cleared.text
    again = await client.patch(
        f"/v1/endpoints/{weather_id}", json={"private_402_enabled": True, "private_hd_xpub": returning}, headers=auth
    )
    assert again.status_code == 200, again.text
    assert await next_index(sessionmaker) == 2
    _, required = await challenge(client)
    assert required.payTo == derive_receive_address(XPUB, 2).address


@pytest.mark.parametrize("returning", [XPUB, fingerprint_alias()], ids=["same", "fingerprint-alias"])
async def test_changing_the_xpub_away_and_back_continues_the_index(
    returning: str, client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """(b) X to Y to X: X comes back at the high-water index, and Y stays reserved for this endpoint."""
    auth = bearer(private_shop.api_key)
    # The "cheap" fixture shares weather's xpub; give it its own so only weather ever held XPUB.
    await make_private(sessionmaker, "cheap", private_hd_xpub=THIRD_ACCOUNT_XPUB)
    await challenge(client)
    await challenge(client)
    weather_id = await _weather_id(sessionmaker)
    for xpub in (OTHER_ACCOUNT_XPUB, returning):
        moved = await client.patch(f"/v1/endpoints/{weather_id}", json={"private_hd_xpub": xpub}, headers=auth)
        assert moved.status_code == 200, moved.text
    assert await next_index(sessionmaker) == 2
    _, required = await challenge(client)
    assert required.payTo == derive_receive_address(returning, 2).address
    taken = await client.post(
        "/v1/endpoints",
        json=endpoint_body(private_hd_xpub=OTHER_ACCOUNT_XPUB, prepaid_only=False, price_sompi=100_000_000),
        headers=auth,
    )
    assert (taken.status_code, taken.json()["error"]) == (422, "private_hd_xpub_invalid"), taken.text


@pytest.mark.parametrize("returning", [XPUB, fingerprint_alias()], ids=["same", "fingerprint-alias"])
async def test_a_cleared_xpub_cannot_be_saved_on_a_new_endpoint(
    returning: str, client: httpx.AsyncClient, private_shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """(c) Clear the xpub, then create a new endpoint with it (either form): refused, it stays reserved."""
    auth = bearer(private_shop.api_key)
    # The "cheap" fixture shares weather's xpub; give it its own so only weather ever held XPUB.
    await make_private(sessionmaker, "cheap", private_hd_xpub=THIRD_ACCOUNT_XPUB)
    await challenge(client)
    weather_id = await _weather_id(sessionmaker)
    cleared = await client.patch(
        f"/v1/endpoints/{weather_id}", json={"private_402_enabled": False, "private_hd_xpub": None}, headers=auth
    )
    assert cleared.status_code == 200, cleared.text
    for xpub in (returning, xpub_variant(version="0390a241")):
        created = await client.post(
            "/v1/endpoints",
            json=endpoint_body(private_hd_xpub=xpub, prepaid_only=False, price_sompi=100_000_000),
            headers=auth,
        )
        assert (created.status_code, created.json()["error"]) == (422, "private_hd_xpub_invalid"), created.text
    fresh = await client.post(
        "/v1/endpoints",
        json=endpoint_body(private_hd_xpub=OTHER_ACCOUNT_XPUB, prepaid_only=False, price_sompi=100_000_000),
        headers=auth,
    )
    assert fresh.status_code == 201, fresh.text
