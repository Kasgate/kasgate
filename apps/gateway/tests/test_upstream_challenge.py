"""A Cloudflare challenge in front of the seller's API after payment is a failed delivery, not the seller's answer.

The only signal is Cloudflare's `cf-mitigated: challenge` response header. A challenge is handled exactly like an
unreachable upstream (`connect_error`, no status): 502 `upstream_error`, redeliverable, credited on-chain once the
attempts are exhausted, refunded on prepaid. A seller's own 403 (even behind Cloudflare, even reading
"Just a moment...") is relayed as the seller's answer and stays delivered / debited. Encrypted (Private 402) calls
follow the same rule.
"""

from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.failed_delivery import sweep_failed_deliveries
from app.models import PrepaidDebit, PrepaidLedgerEntry, Settlement, SettlementStatus
from app.proxy import is_upstream_challenge
from app.schemas import (
    HEADER_FAILED_DELIVERY_CREDIT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    PaymentRequired,
    compute_fee_split,
)
from tests.conftest import (
    PRICE_SOMPI,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    make_signature_header,
    paid_headers,
    seed_endpoint,
)
from tests.test_failed_delivery_credit import WINDOW_PAST, _age, _receipt
from tests.test_prepaid import CHEAP_SOMPI, CREDIT_SOMPI, add_endpoint, balance_row, fund, prepaid_call, receipt_of
from tests.test_private402 import ENCRYPTED, OTHER_XPUB, b64url, envelope_bytes, make_private, paid_private_call

TX = "cf" * 32
SPLIT = compute_fee_split(PRICE_SOMPI)
ENCRYPTED_TYPE = "application/kasgate-encrypted+json"
CHALLENGE_PAGE = (
    b'<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title></head>'
    b"<body><noscript>Enable JavaScript and cookies to continue</noscript></body></html>"
)
# What a seller behind Cloudflare sends with its own answers: Cloudflare's server and ray headers, no cf-mitigated.
CLOUDFLARE_EDGE = {"Server": "cloudflare", "CF-RAY": "8f1c2d3e4f5a6b7c-SIN"}


def cf_challenge(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        403,
        content=CHALLENGE_PAGE,
        headers={**CLOUDFLARE_EDGE, "cf-mitigated": "challenge", "Content-Type": "text/html; charset=UTF-8"},
    )


def seller_403(_request: httpx.Request) -> httpx.Response:
    """The seller's own 403, behind Cloudflare, whose page even reads "Just a moment...": still the seller's answer."""
    return httpx.Response(
        403, content=CHALLENGE_PAGE, headers={**CLOUDFLARE_EDGE, "Content-Type": "text/html; charset=UTF-8"}
    )


@pytest.fixture
async def shop(sessionmaker: async_sessionmaker[AsyncSession]) -> Seed:
    """ "weather" (20 KAS, on-chain) and "cheap" (1_000 sompi, prepaid_only)."""
    seed = await seed_endpoint(sessionmaker)
    await add_endpoint(sessionmaker, seed.merchant_id, "cheap")
    return seed


async def settlement(maker: async_sessionmaker[AsyncSession]) -> Settlement:
    async with maker() as session:
        return (await session.execute(select(Settlement))).scalar_one()


async def credits(maker: async_sessionmaker[AsyncSession]) -> list[PrepaidLedgerEntry]:
    async with maker() as session:
        return list(
            (
                await session.execute(
                    select(PrepaidLedgerEntry).where(PrepaidLedgerEntry.kind == "failed_delivery_credit")
                )
            ).scalars()
        )


async def debits(maker: async_sessionmaker[AsyncSession]) -> list[tuple[str, int | None]]:
    async with maker() as session:
        return [
            (row.status, row.upstream_status_code) for row in (await session.execute(select(PrepaidDebit))).scalars()
        ]


def assert_gateway_upstream_error(response: httpx.Response) -> None:
    """The gateway's own plaintext 502, never Cloudflare's page."""
    assert response.status_code == 502, response.text
    assert response.json()["error"] == "upstream_error"
    assert b"Just a moment" not in response.content
    assert "cf-mitigated" not in response.headers
    assert ENCRYPTED not in response.headers


# ---------------------------------------------------------------- detector


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([("cf-mitigated", "challenge")], True),
        ([("CF-Mitigated", "challenge")], True),
        ([("cf-mitigated", "  Challenge \t")], True),
        ([("cf-mitigated", "other"), ("cf-mitigated", "challenge")], True),
        ([], False),
        ([("cf-mitigated", "")], False),
        ([("cf-mitigated", "block")], False),
        ([("cf-mitigated", "challenged")], False),
        ([("cf-mitigated", "challenge, other")], False),
        ([("x-cf-mitigated", "challenge")], False),
        ([("server", "cloudflare"), ("cf-ray", "8f1c2d3e4f5a6b7c-SIN")], False),
    ],
)
def test_only_the_cf_mitigated_challenge_header_marks_a_challenge(
    headers: list[tuple[str, str]], expected: bool
) -> None:
    assert is_upstream_challenge(httpx.Headers(headers)) is expected


# ---------------------------------------------------------------- on-chain, plaintext


async def test_a_challenge_after_an_on_chain_payment_is_a_failed_delivery_and_credited(
    client: httpx.AsyncClient,
    shop: Seed,
    upstream: Upstream,
    stub_engine: StubEngine,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(redelivery_max_attempts=1)
    upstream.handler = cf_challenge
    response = await client.get("/p/weather", headers=await paid_headers(client, TX))
    assert_gateway_upstream_error(response)
    assert HEADER_PAYMENT_RESPONSE in response.headers
    receipt = _receipt(response)
    assert (receipt.txId, receipt.kind, receipt.reason) == (TX, "failed_delivery_credit", "attempts_exhausted")
    assert int(receipt.creditSompi) == SPLIT.merchant_sompi
    assert stub_engine.calls == [TX]
    row = await settlement(sessionmaker)
    assert row.status == SettlementStatus.SETTLED
    assert (row.delivery_outcome, row.delivery_failure, row.upstream_status_code) == ("credited", "connect_error", None)
    [entry] = await credits(sessionmaker)
    assert (entry.tx_id, entry.amount_sompi, entry.credit_reason) == (TX, SPLIT.merchant_sompi, "attempts_exhausted")
    assert entry.note == "upstream no response after 1 delivery (attempts_exhausted)"


async def test_a_challenge_stays_redeliverable_like_an_unreachable_upstream(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    upstream.handler = cf_challenge
    headers = await paid_headers(client, TX)
    first = await client.get("/p/weather", headers=headers)
    assert_gateway_upstream_error(first)
    assert HEADER_FAILED_DELIVERY_CREDIT not in first.headers
    failed = await settlement(sessionmaker)
    assert (failed.delivery_outcome, failed.delivery_failure, failed.upstream_status_code) == (
        "failed",
        "connect_error",
        None,
    )
    upstream.handler = None
    second = await client.get("/p/weather", headers=headers)
    assert second.status_code == 200 and second.json() == {"ok": True}
    delivered = await settlement(sessionmaker)
    assert (delivered.delivery_outcome, delivered.upstream_status_code, delivered.delivery_attempts) == (
        "delivered",
        200,
        2,
    )
    assert await credits(sessionmaker) == []


async def test_a_sellers_own_403_after_payment_is_delivered_and_never_credited(
    client: httpx.AsyncClient,
    shop: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(redelivery_max_attempts=1)
    upstream.handler = seller_403
    response = await client.get("/p/weather", headers=await paid_headers(client, TX))
    assert response.status_code == 403
    assert response.content == CHALLENGE_PAGE
    assert HEADER_PAYMENT_RESPONSE in response.headers
    assert HEADER_FAILED_DELIVERY_CREDIT not in response.headers
    row = await settlement(sessionmaker)
    assert (row.delivery_outcome, row.delivery_failure, row.upstream_status_code) == ("delivered", None, 403)
    await _age(sessionmaker, WINDOW_PAST)
    assert await sweep_failed_deliveries(sessionmaker, limit=10) == 0
    assert await credits(sessionmaker) == []


# ---------------------------------------------------------------- prepaid, plaintext


async def test_a_challenge_on_a_prepaid_call_refunds_the_debit(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await fund(client)
    upstream.handler = cf_challenge
    response = await prepaid_call(client)
    assert_gateway_upstream_error(response)
    assert response.json()["message"].endswith("; the debit was refunded")
    receipt = receipt_of(response)
    assert (receipt.status, receipt.balanceSompi) == ("refunded", str(CREDIT_SOMPI))
    assert await debits(sessionmaker) == [("refunded", None)]
    balance = await balance_row(sessionmaker, shop.merchant_id)
    assert balance is not None and (balance.balance_sompi, balance.debited_sompi) == (CREDIT_SOMPI, 0)


async def test_a_sellers_own_403_on_a_prepaid_call_stays_debited(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await fund(client)
    upstream.handler = seller_403
    response = await prepaid_call(client)
    assert response.status_code == 403 and response.content == CHALLENGE_PAGE
    assert receipt_of(response).status == "debited"
    assert await debits(sessionmaker) == [("debited", 403)]
    balance = await balance_row(sessionmaker, shop.merchant_id)
    assert balance is not None and balance.balance_sompi == CREDIT_SOMPI - CHEAP_SOMPI


# ---------------------------------------------------------------- encrypted (Private 402)


def sealed_reply(status: int) -> tuple[bytes, Any]:
    reply = envelope_bytes(epk=b64url(b"\x0c" * 32))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=reply, headers={ENCRYPTED: "1", "Content-Type": ENCRYPTED_TYPE})

    return reply, handler


async def encrypted_prepaid_call(client: httpx.AsyncClient) -> httpx.Response:
    return await paid_private_call(
        client,
        "/p/cheap",
        envelope_bytes(ct=b64url(b"\x0b" * 64)),
        [(ENCRYPTED, "1"), ("Content-Type", ENCRYPTED_TYPE)],
    )


async def test_a_challenge_on_an_encrypted_prepaid_call_is_a_failed_delivery(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await make_private(sessionmaker, "cheap", private_hd_xpub=OTHER_XPUB)
    await fund(client)
    upstream.handler = cf_challenge
    response = await encrypted_prepaid_call(client)
    assert_gateway_upstream_error(response)
    assert receipt_of(response).status == "refunded"
    assert await debits(sessionmaker) == [("refunded", None)]
    (forwarded,) = upstream.requests
    assert forwarded.headers.get_list(ENCRYPTED) == ["1"]


async def test_a_sealed_seller_403_on_an_encrypted_call_is_delivered_sealed(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await make_private(sessionmaker, "cheap", private_hd_xpub=OTHER_XPUB)
    await fund(client)
    reply, upstream.handler = sealed_reply(403)
    response = await encrypted_prepaid_call(client)
    assert response.status_code == 403
    assert response.content == reply
    assert response.headers[ENCRYPTED] == "1"
    assert response.headers["content-type"] == ENCRYPTED_TYPE
    assert receipt_of(response).status == "debited"
    assert await debits(sessionmaker) == [("debited", 403)]


async def test_a_challenge_on_an_encrypted_on_chain_call_is_a_failed_delivery_and_credited(
    client: httpx.AsyncClient,
    shop: Seed,
    upstream: Upstream,
    stub_engine: StubEngine,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(redelivery_max_attempts=1)
    await make_private(sessionmaker, "weather")
    body = envelope_bytes(ct=b64url(b"\x0b" * 64))
    headers = {ENCRYPTED: "1", "Content-Type": ENCRYPTED_TYPE}
    gateway_402 = await client.post("/p/weather", content=body, headers=headers)
    assert gateway_402.status_code == 402, gateway_402.text
    required = PaymentRequired.from_header(gateway_402.headers[HEADER_PAYMENT_REQUIRED])
    upstream.handler = cf_challenge
    response = await client.post(
        "/p/weather",
        content=body,
        headers={**headers, HEADER_PAYMENT_SIGNATURE: make_signature_header(TX, required.nonce)},
    )
    assert_gateway_upstream_error(response)
    assert HEADER_PAYMENT_RESPONSE in response.headers
    assert _receipt(response).reason == "attempts_exhausted"
    assert stub_engine.calls == [TX]
    row = await settlement(sessionmaker)
    assert (row.delivery_outcome, row.delivery_failure, row.upstream_status_code) == ("credited", "connect_error", None)
    assert row.private_hd_index == 0
    (forwarded,) = upstream.requests
    assert forwarded.content == body
    assert forwarded.headers.get_list(ENCRYPTED) == ["1"]
