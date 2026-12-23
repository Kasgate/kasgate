"""Round 2 red-team regressions for PR #187: payer-bound KasRelay idempotency, fees, manifest parsing."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.fees import HEADER_FEE_VERSION
from app.models import PrepaidDebit, Settlement
from app.proxy import HEADER_IDEMPOTENCY_KEY, HEADER_IDEMPOTENT_REPLAY
from app.schemas import (
    HEADER_CHANNEL_VOUCHER,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    PaymentRequired,
    compute_fee_split,
)
from tests.conftest import (
    OTHER_KEY,
    PAYER_ADDRESS,
    Seed,
    SettingsOverride,
    Upstream,
    make_signature_header,
)
from tests.test_api import bearer, endpoint_payload
from tests.test_prepaid import debit_header, fund, get_debit_challenge

V2 = {HEADER_FEE_VERSION: "2"}
PRICE = 2_000_000_000


async def _kasrelay(client: httpx.AsyncClient, seeded: Seed, slug: str, **extra: Any) -> None:
    resp = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug=slug, agent_roles=["kaspa-node"], price_sompi=PRICE, **extra),
        headers=bearer(seeded),
    )
    assert resp.status_code == 201, resp.text


async def _nonce(client: httpx.AsyncClient, slug: str) -> str:
    ch = await client.get(f"/p/{slug}", headers=V2)
    return PaymentRequired.from_header(ch.headers[HEADER_PAYMENT_REQUIRED]).nonce


def _receipt_of(response: httpx.Response) -> Any:
    return json.loads(base64.b64decode(response.headers[HEADER_PAYMENT_RESPONSE]))["extensions"]["kasgate"]["receipt"]


async def _count(maker: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with maker() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


# ---------------------------------------------------------------- HIGH-1: payer-bound idempotency


async def test_garbage_payment_signature_with_victim_idempotency_key_gets_402(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    await _kasrelay(client, seeded, "kr-h1-garbage")
    victim = {
        **V2,
        HEADER_PAYMENT_SIGNATURE: make_signature_header("a1" * 32, await _nonce(client, "kr-h1-garbage")),
        HEADER_IDEMPOTENCY_KEY: "victim-key-garbage",
    }
    paid = await client.get("/p/kr-h1-garbage", headers=victim)
    assert paid.status_code == 200
    victim_receipt = _receipt_of(paid)

    garbage_headers = [
        "garbage",
        base64.b64encode(b"{}").decode(),
        base64.b64encode(b'{"txId":"00"}').decode(),
        # Well-formed v1 payload whose payerProof is not a signature by payerAddress.
        make_signature_header("a2" * 32, "bb" * 16, proof="00" * 64),
    ]
    for garbage in garbage_headers:
        attack = await client.get(
            "/p/kr-h1-garbage",
            headers={**V2, HEADER_PAYMENT_SIGNATURE: garbage, HEADER_IDEMPOTENCY_KEY: "victim-key-garbage"},
        )
        assert attack.status_code == 402, (garbage, attack.status_code, attack.text)
        assert attack.content != paid.content or HEADER_PAYMENT_RESPONSE not in attack.headers
        assert HEADER_PAYMENT_RESPONSE not in attack.headers
        assert HEADER_IDEMPOTENT_REPLAY not in attack.headers
        assert victim_receipt["gateway_signature"] not in attack.text

    # The victim's settled txId with a forged proof: rejected (409 payment_replayed), never the cached outcome.
    forged_victim_tx = await client.get(
        "/p/kr-h1-garbage",
        headers={
            **V2,
            HEADER_PAYMENT_SIGNATURE: make_signature_header("a1" * 32, "bb" * 16, proof="11" * 64),
            HEADER_IDEMPOTENCY_KEY: "victim-key-garbage",
        },
    )
    assert forged_victim_tx.status_code in (402, 409)
    assert HEADER_PAYMENT_RESPONSE not in forged_victim_tx.headers
    assert HEADER_IDEMPOTENT_REPLAY not in forged_victim_tx.headers

    # No payment credential at all + victim key: still the ordinary 402 challenge.
    unpaid = await client.get("/p/kr-h1-garbage", headers={**V2, HEADER_IDEMPOTENCY_KEY: "victim-key-garbage"})
    assert unpaid.status_code == 402
    assert HEADER_PAYMENT_RESPONSE not in unpaid.headers

    # The victim's legitimate retry still replays.
    retry = await client.get("/p/kr-h1-garbage", headers=victim)
    assert retry.status_code == 200
    assert retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert retry.content == paid.content
    assert _receipt_of(retry) == victim_receipt
    assert len(upstream.requests) == 1
    assert await _count(sessionmaker, Settlement) == 1


async def test_different_payer_same_idempotency_key_never_sees_victim_outcome(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    await _kasrelay(client, seeded, "kr-h1-other")
    key = "shared-idem-key"
    victim = {
        **V2,
        HEADER_PAYMENT_SIGNATURE: make_signature_header("b1" * 32, await _nonce(client, "kr-h1-other")),
        HEADER_IDEMPOTENCY_KEY: key,
    }
    paid = await client.get("/p/kr-h1-other", headers=victim)
    assert paid.status_code == 200
    victim_receipt = _receipt_of(paid)

    # A different authenticated payer reusing the victim's Idempotency-Key pays on its own: its key is scoped to its
    # own payer identity, so it never sees the victim's cached body or receipt.
    upstream.handler = lambda _req: httpx.Response(200, json={"who": "other-payer-result"})
    other = {
        **V2,
        HEADER_PAYMENT_SIGNATURE: make_signature_header(
            "b2" * 32, await _nonce(client, "kr-h1-other"), payer_key=OTHER_KEY
        ),
        HEADER_IDEMPOTENCY_KEY: key,
    }
    resp = await client.get("/p/kr-h1-other", headers=other)
    assert resp.status_code == 200, resp.text
    assert HEADER_IDEMPOTENT_REPLAY not in resp.headers
    assert resp.content != paid.content
    assert _receipt_of(resp) != victim_receipt
    assert _receipt_of(resp)["txid"] == "b2" * 32
    assert len(upstream.requests) == 2
    assert await _count(sessionmaker, Settlement) == 2

    # Each payer's own retry replays only its own outcome.
    other_retry = await client.get("/p/kr-h1-other", headers=other)
    assert other_retry.status_code == 200 and other_retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert other_retry.content == resp.content
    assert len(upstream.requests) == 2

    # Victim retry unaffected.
    retry = await client.get("/p/kr-h1-other", headers=victim)
    assert retry.status_code == 200 and retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert _receipt_of(retry) == victim_receipt


async def test_same_payer_retry_with_changed_forwarded_header_conflicts(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    await _kasrelay(client, seeded, "kr-low1")
    headers = {
        **V2,
        HEADER_PAYMENT_SIGNATURE: make_signature_header("c1" * 32, await _nonce(client, "kr-low1")),
        HEADER_IDEMPOTENCY_KEY: "low1-key",
        "Accept": "application/json",
    }
    paid = await client.get("/p/kr-low1", headers=headers)
    assert paid.status_code == 200
    same = await client.get("/p/kr-low1", headers=headers)
    assert same.status_code == 200 and same.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    changed = await client.get("/p/kr-low1", headers={**headers, "Accept": "text/plain"})
    assert changed.status_code == 409, changed.text
    assert changed.json()["error"] == "idempotency_conflict"
    added = await client.get("/p/kr-low1", headers={**headers, "X-Custom-Forwarded": "1"})
    assert added.status_code == 409
    assert len(upstream.requests) == 1


async def test_prepaid_kasrelay_idempotent_retry_is_bound_to_the_debit_signer(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    await _kasrelay(client, seeded, "kr-h1-prepaid")
    await fund(client, 4_000_000_000, slug="kr-h1-prepaid")
    challenge = await get_debit_challenge(client, slug="kr-h1-prepaid", path="/p/kr-h1-prepaid")
    good = debit_header(challenge)
    victim = {**V2, HEADER_PREPAID_DEBIT: good, HEADER_IDEMPOTENCY_KEY: "prepaid-victim-key"}
    paid = await client.get("/p/kr-h1-prepaid", headers=victim)
    assert paid.status_code == 200, paid.text
    debits = await _count(sessionmaker, PrepaidDebit)

    retry = await client.get("/p/kr-h1-prepaid", headers=victim)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert retry.content == paid.content

    # Knowing the victim's nonce is not enough: a forged signature never reaches the cached outcome.
    from app.schemas import PrepaidDebitHeader

    forged = PrepaidDebitHeader(nonce=challenge.nonce, signature="00" * 64).to_header()
    attack = await client.get(
        "/p/kr-h1-prepaid",
        headers={**V2, HEADER_PREPAID_DEBIT: forged, HEADER_IDEMPOTENCY_KEY: "prepaid-victim-key"},
    )
    assert attack.status_code != 200
    assert HEADER_IDEMPOTENT_REPLAY not in attack.headers
    wrong_key = debit_header(challenge, OTHER_KEY)
    attack2 = await client.get(
        "/p/kr-h1-prepaid",
        headers={**V2, HEADER_PREPAID_DEBIT: wrong_key, HEADER_IDEMPOTENCY_KEY: "prepaid-victim-key"},
    )
    assert attack2.status_code != 200
    assert HEADER_IDEMPOTENT_REPLAY not in attack2.headers
    assert await _count(sessionmaker, PrepaidDebit) == debits
    assert len(upstream.requests) == 1


# ---------------------------------------------------------------- MEDIUM-1: KasRelay prepaid deposit quote fee


# ---------------------------------------------------------------- HIGH-1: channel voucher rail


async def test_channel_voucher_idempotency_is_bound_to_the_buyer_signature(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    from app.schemas import HEADER_RECEIPT
    from tests.test_channel_gateway import (
        OTHER_SECRET,
        PRICE_SOMPI,
        insert_channel,
        set_endpoint_channels,
        voucher_header,
    )

    override_settings(channels_enabled="true", receipt_signing_key="11" * 32)
    client._transport.app.state.channel_lookup = object()  # type: ignore[attr-defined]
    slug = "kr-h1-channel"
    resp = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(slug=slug, agent_roles=["kaspa-node"], price_sompi=PRICE_SOMPI),
        headers=bearer(seeded),
    )
    assert resp.status_code == 201, resp.text
    await set_endpoint_channels(sessionmaker, slug, True)
    seed = Seed(merchant_id=seeded.merchant_id, endpoint_id=seeded.endpoint_id, slug=slug, api_key=seeded.api_key)
    await insert_channel(sessionmaker, seed)

    key = {HEADER_IDEMPOTENCY_KEY: "channel-victim-key"}
    paid = await client.get(f"/p/{slug}", headers={**voucher_header(1, PRICE_SOMPI), **key})
    assert paid.status_code == 200, paid.text
    victim_receipt = paid.headers[HEADER_RECEIPT]

    retry = await client.get(f"/p/{slug}", headers={**voucher_header(1, PRICE_SOMPI), **key})
    assert retry.status_code == 200, retry.text
    assert retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert retry.headers[HEADER_RECEIPT] == victim_receipt

    # The victim's voucher re-signed by another key, or garbage, never reaches the cached outcome.
    for bad in (voucher_header(1, PRICE_SOMPI, secret=OTHER_SECRET), {HEADER_CHANNEL_VOUCHER: "garbage"}):
        attack = await client.get(f"/p/{slug}", headers={**bad, **key})
        assert attack.status_code != 200
        assert HEADER_IDEMPOTENT_REPLAY not in attack.headers
        assert attack.headers.get(HEADER_RECEIPT) != victim_receipt
    assert len(upstream.requests) == 1


# ---------------------------------------------------------------- MEDIUM-1: prepaid deposit quote fee


BIG_DEPOSIT = 10_000_000_000  # 100 KAS: 1.5 % = 150_000_000, 1.0 % = 100_000_000 (both above the 0.2 KAS floor)


async def _quote(client: httpx.AsyncClient, slug: str, *, v2: bool) -> dict[str, Any]:
    resp = await client.post(
        "/v1/prepaid/deposits/quote",
        json={"slug": slug, "payer_address": PAYER_ADDRESS, "amount_sompi": BIG_DEPOSIT},
        headers=V2 if v2 else {},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


async def test_kasrelay_prepaid_deposit_quote_charges_150_bps(
    client: httpx.AsyncClient, seeded: Seed, redis: Any
) -> None:
    from app.prepaid import prepaid_deposit_key

    await _kasrelay(client, seeded, "kr-fee-quote")
    for v2 in (True, False):
        quote = await _quote(client, "kr-fee-quote", v2=v2)
        expected = compute_fee_split(BIG_DEPOSIT, fee_bps=150)
        assert quote["fee_sompi"] == str(expected.fee_sompi) == "150000000"
        assert quote["credit_sompi"] == str(expected.merchant_sompi)
        required = PaymentRequired.model_validate(quote["required"])
        assert required.fee_amount_sompi == 150_000_000
        if v2:
            assert required.fee_bps == 150
        stored = json.loads(await redis.get(prepaid_deposit_key(required.nonce)))
        assert stored["required"]["platformFee"]["feeAmount"] == "150000000"

    # Non-KasRelay endpoints keep the fee-version rate: 100 bps under v2, legacy 150 bps otherwise.
    std_v2 = await _quote(client, seeded.slug, v2=True)
    assert std_v2["fee_sompi"] == str(compute_fee_split(BIG_DEPOSIT, fee_bps=100).fee_sompi) == "100000000"
    std_v1 = await _quote(client, seeded.slug, v2=False)
    assert std_v1["fee_sompi"] == "150000000"


async def test_kasrelay_prepaid_deposit_credits_the_150_bps_split(client: httpx.AsyncClient, seeded: Seed) -> None:
    from tests.test_prepaid import post_deposit, quote_deposit

    await _kasrelay(client, seeded, "kr-fee-deposit")
    quote = await quote_deposit(client, BIG_DEPOSIT, slug="kr-fee-deposit")
    resp = await post_deposit(client, quote, tx_id="d1" * 32)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["fee_sompi"] == "150000000"
    assert body["credit_sompi"] == str(BIG_DEPOSIT - 150_000_000)
