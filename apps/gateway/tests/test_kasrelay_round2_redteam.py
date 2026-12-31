"""Round 2 red-team regressions for PR #187: payer-bound KasRelay idempotency, fees, manifest parsing."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.fees import HEADER_FEE_VERSION
from app.kaspa_engine import VerifiedPayment
from app.models import PrepaidDebit, Settlement
from app.mpp import HEADER_AUTHORIZATION
from app.proxy import HEADER_IDEMPOTENCY_KEY, HEADER_IDEMPOTENT_REPLAY
from app.schemas import (
    HEADER_CHANNEL_VOUCHER,
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    K402UtxoOffer,
    PaymentRequired,
    compute_fee_split,
)
from tests.conftest import (
    OTHER_KEY,
    PAYER_ADDRESS,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    make_signature_header,
)
from tests.test_api import bearer, endpoint_payload
from tests.test_mpp_kaspa import _encode_credential, _parse_www_authenticate_headers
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


async def test_garbage_payment_signature_with_victim_idempotency_key_is_rejected(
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
        expected = 402 if garbage == garbage_headers[-1] else 400
        assert attack.status_code == expected, (garbage, attack.status_code, attack.text)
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


# ---------------------------------------------------------------- Round 3 MEDIUM: txid-only rails (k402, MPP txid)


@pytest.fixture
def k402_stub(stub_engine: StubEngine, monkeypatch: pytest.MonkeyPatch) -> StubEngine:
    async def verify_k402(
        tx_id: str, offer: K402UtxoOffer, *, required_payload: bytes | None = None
    ) -> VerifiedPayment:
        return VerifiedPayment(
            tx_id=tx_id,
            payer_address=None,
            total_sompi=offer.total_sompi,
            merchant_sompi=offer.merchant_sompi,
            fee_sompi=offer.fee_sompi,
        )

    monkeypatch.setattr(stub_engine, "verify_k402", verify_k402, raising=False)
    return stub_engine


async def _k402_offer(client: httpx.AsyncClient, slug: str) -> K402UtxoOffer:
    ch = await client.get(f"/p/{slug}", headers=V2)
    assert ch.status_code == 402, ch.text
    return K402UtxoOffer.model_validate(ch.json()["accepts"][1])


def _assert_no_leak(attack: httpx.Response, paid: httpx.Response) -> None:
    assert attack.status_code in (402, 409), (attack.status_code, attack.text)
    assert HEADER_IDEMPOTENT_REPLAY not in attack.headers
    assert HEADER_PAYMENT_RESPONSE not in attack.headers
    assert attack.content != paid.content
    assert _receipt_of(paid)["gateway_signature"] not in attack.text


def _assert_replay(retry: httpx.Response, paid: httpx.Response) -> None:
    assert retry.status_code == 200, retry.text
    assert retry.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert retry.content == paid.content
    assert _receipt_of(retry) == _receipt_of(paid)


async def test_k402_idempotent_replay_is_bound_to_the_server_issued_payment_id(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
    k402_stub: StubEngine,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    slug = "kr-r3-k402"
    await _kasrelay(client, seeded, slug)
    offer_1 = await _k402_offer(client, slug)
    txid = "e1" * 32
    key = {HEADER_IDEMPOTENCY_KEY: "k402-victim-key"}
    victim = {**V2, HEADER_K402_PAYMENT: f"kaspa-utxo {txid} {offer_1.payment_id}", **key}
    paid = await client.get(f"/p/{slug}", headers=victim)
    assert paid.status_code == 200, paid.text

    # Attacker's own fresh, server-issued payment_id + the victim's public txid + the victim's Idempotency-Key.
    offer_2 = await _k402_offer(client, slug)
    assert offer_2.payment_id != offer_1.payment_id
    attack = await client.get(
        f"/p/{slug}", headers={**V2, HEADER_K402_PAYMENT: f"kaspa-utxo {txid} {offer_2.payment_id}", **key}
    )
    _assert_no_leak(attack, paid)

    # A payment_id the gateway never issued.
    unknown = await client.get(
        f"/p/{slug}", headers={**V2, HEADER_K402_PAYMENT: f"kaspa-utxo {txid} p_0123456789abcdef", **key}
    )
    _assert_no_leak(unknown, paid)

    # Missing / empty payment_id.
    for header in (f"kaspa-utxo {txid}", f"kaspa-utxo {txid} ", "kaspa-utxo " + txid + "  "):
        missing = await client.get(f"/p/{slug}", headers={**V2, HEADER_K402_PAYMENT: header, **key})
        assert missing.status_code in (400, 402), (header, missing.status_code, missing.text)
        assert HEADER_IDEMPOTENT_REPLAY not in missing.headers
        assert HEADER_PAYMENT_RESPONSE not in missing.headers
        assert _receipt_of(paid)["gateway_signature"] not in missing.text

    _assert_replay(await client.get(f"/p/{slug}", headers=victim), paid)
    assert len(upstream.requests) == 1
    assert await _count(sessionmaker, Settlement) == 1


async def _mpp_charge(client: httpx.AsyncClient, slug: str) -> dict[str, str]:
    ch = await client.get(f"/p/{slug}", headers=V2)
    assert ch.status_code == 402, ch.text
    return _parse_www_authenticate_headers(ch)["charge"]


async def test_mpp_txid_idempotent_replay_is_bound_to_the_verified_challenge(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
    k402_stub: StubEngine,
) -> None:
    override_settings(receipt_signing_key="11" * 32)
    slug = "kr-r3-mpp"
    await _kasrelay(client, seeded, slug)
    challenge_1 = await _mpp_charge(client, slug)
    txid = "e2" * 32
    key = {HEADER_IDEMPOTENCY_KEY: "mpp-victim-key"}
    victim = {
        **V2,
        HEADER_AUTHORIZATION: _encode_credential(challenge_1, {"type": "txid", "txid": txid}),
        **key,
    }
    paid = await client.get(f"/p/{slug}", headers=victim)
    assert paid.status_code == 200, paid.text

    # Attacker obtains a fresh challenge and presents it with the victim's public txid + Idempotency-Key.
    challenge_2 = await _mpp_charge(client, slug)
    assert challenge_2["id"] != challenge_1["id"]
    attack = await client.get(
        f"/p/{slug}",
        headers={**V2, HEADER_AUTHORIZATION: _encode_credential(challenge_2, {"type": "txid", "txid": txid}), **key},
    )
    _assert_no_leak(attack, paid)

    # A tampered challenge id never verifies.
    tampered = dict(challenge_1) | {"id": challenge_1["id"][:-1] + ("0" if challenge_1["id"][-1] != "0" else "1")}
    bad = await client.get(
        f"/p/{slug}",
        headers={**V2, HEADER_AUTHORIZATION: _encode_credential(tampered, {"type": "txid", "txid": txid}), **key},
    )
    _assert_no_leak(bad, paid)

    _assert_replay(await client.get(f"/p/{slug}", headers=victim), paid)
    assert len(upstream.requests) == 1
    assert await _count(sessionmaker, Settlement) == 1
