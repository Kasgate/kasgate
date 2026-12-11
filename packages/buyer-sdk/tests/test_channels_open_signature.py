"""Signed channel registration (`buyer_sig`) and the price/slug checks of the registration answer.

The gateway side of these tests is `FakeGateway._open` (channels_support), which verifies `buyer_sig` with the pure-Python
BIP-340 reference of the shared vector generator, over `merchant_pubkey` exactly as sent."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import kaspa
import pytest
from channels_support import (
    BUYER_KEY,
    BUYER_PUB,
    CAPACITY,
    MERCHANT_PUB,
    OPEN_REF,
    PRICE,
    SLUG,
    FakeChain,
    FakeGateway,
)
from test_channels_buyer import URL, Env

import kasgate_client.channel_protocol as cp
from kasgate_client import (
    ChannelProtocolError,
    ChannelStateError,
    ConfigurationError,
)
from kasgate_client.channel_state import ChannelStateStore

VECTOR_PATH = Path(__file__).with_name("vectors") / "channel_open_v1.json"
VECTOR: dict[str, Any] = json.loads(VECTOR_PATH.read_text())
CASES = {case["name"]: case for case in VECTOR["cases"]}
FUNDING = "de" * 32


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def sdk_digest(fields: dict[str, Any]) -> bytes:
    return cp.channel_open_digest(
        fields["slug"],
        fields["funding_txid"],
        fields["output_index"],
        fields["buyer_pubkey"],
        fields["capacity_sompi"],
        fields.get("merchant_pubkey"),
    )


def verifies(body: dict[str, Any]) -> bool:
    """Gateway-style check of a POST /v1/channels body with the independent reference verifier."""
    return bool(
        OPEN_REF.schnorr_verify(
            OPEN_REF.open_digest(OPEN_REF.open_message(body)),
            bytes.fromhex(body["buyer_pubkey"]),
            bytes.fromhex(body["buyer_sig"]),
        )
    )


def voucher_requests(env: Env) -> list[str]:
    return [r.url.path for r in env.gw.requests if r.url.path.startswith("/v1/proxy/")]


# ------------------------------------------------------------------------------------- the shared vector


def test_vector_file_is_current() -> None:
    assert json.loads(json.dumps(OPEN_REF.build())) == VECTOR


def test_reference_signer_matches_the_official_bip340_vector() -> None:
    sig = OPEN_REF.schnorr_sign(bytes(32), (3).to_bytes(32, "big"), bytes(32))
    assert sig.hex().upper() == (
        "E907831F80848D1069A5371B402410364BDF1C5F8307B0084C55F1CE2DCA8215"
        "25F66A4A85EA8B71E482A74F382D2CE5EBEEE8FDB2172F477DF4900D310536C0"
    )


def test_vector_keys_are_the_sdk_keys() -> None:
    assert (
        VECTOR["buyer_pubkey"]
        == BUYER_PUB
        == cp.xonly_pubkey_hex(kaspa.PrivateKey(VECTOR["buyer_private_key"]))
    )
    assert VECTOR["merchant_pubkey"] == MERCHANT_PUB
    assert VECTOR["tag_hash"] == hashlib.sha256(cp.OPEN_TAG.encode()).hexdigest()
    assert cp.OPEN_TAG == VECTOR["tag"] == "KasGate-Channel-Open-v1"
    assert cp.OPEN_DOMAIN == VECTOR["domain_line"]


@pytest.mark.parametrize("name", sorted(CASES))
def test_sdk_message_digest_and_signature_match_the_vector(name: str) -> None:
    case = CASES[name]
    fields = case["request_fields"]
    message = cp.channel_open_message(
        fields["slug"],
        fields["funding_txid"],
        fields["output_index"],
        fields["buyer_pubkey"],
        fields["capacity_sompi"],
        fields.get("merchant_pubkey"),
    )
    assert message.hex() == case["message_hex"]
    assert message.decode("ascii") == case["message_utf8"]
    digest = sdk_digest(fields)
    assert digest.hex() == case["digest"]
    # the vector signature verifies against the digest
    pub = bytes.fromhex(VECTOR["buyer_pubkey"])
    assert OPEN_REF.schnorr_verify(digest, pub, bytes.fromhex(case["signature"]))
    # and so does a fresh SDK signature (random aux data, so a different value)
    request = cp.ChannelOpenRequest.signed(
        kaspa.PrivateKey(VECTOR["buyer_private_key"]), **fields
    )
    assert (
        len(request.buyer_sig) == 128 and request.buyer_sig == request.buyer_sig.lower()
    )
    assert OPEN_REF.schnorr_verify(digest, pub, bytes.fromhex(request.buyer_sig))
    # a signature never verifies for another case's digest
    other = next(c for n, c in CASES.items() if n != name)
    assert not OPEN_REF.schnorr_verify(
        bytes.fromhex(other["digest"]), pub, bytes.fromhex(case["signature"])
    )


def test_merchant_pubkey_present_and_absent_sign_different_messages() -> None:
    without = CASES["without-merchant-pubkey"]
    with_merchant = CASES["with-merchant-pubkey"]
    assert without["request_fields"] == {
        k: v
        for k, v in with_merchant["request_fields"].items()
        if k != "merchant_pubkey"
    }
    assert without["message_hex"] != with_merchant["message_hex"]
    assert without["digest"] != with_merchant["digest"]
    # absent = an EMPTY last line (so the message ends with one LF), present = the 64 hex characters
    assert without["message_utf8"].split("\n") == [
        "kasgate-channel-open-v1",
        "testnet-10",
        "kaspa-network",
        without["request_fields"]["funding_txid"],
        "1",
        BUYER_PUB,
        "500000000",
        "",
    ]
    assert with_merchant["message_utf8"].endswith("\n" + MERCHANT_PUB)
    # a signature made without the merchant line is not valid for a request that names a merchant key, and vice versa
    body = {**with_merchant["request_fields"], "buyer_sig": without["signature"]}
    assert not verifies(body)
    body = {**without["request_fields"], "buyer_sig": with_merchant["signature"]}
    assert not verifies(body)
    assert verifies(
        {**with_merchant["request_fields"], "buyer_sig": with_merchant["signature"]}
    )


def test_signed_request_signs_exactly_the_fields_it_sends() -> None:
    key = kaspa.PrivateKey(BUYER_KEY)
    common: dict[str, Any] = {
        "slug": SLUG + "-x",
        "funding_txid": FUNDING,
        "output_index": 3,
        "buyer_pubkey": BUYER_PUB,
        "capacity_sompi": CAPACITY,
    }
    plain = cp.ChannelOpenRequest.signed(key, **common).to_json_body()
    assert "merchant_pubkey" not in plain and "expected_price_sompi" not in plain
    assert verifies(plain)
    named = cp.ChannelOpenRequest.signed(
        key, **common, merchant_pubkey=MERCHANT_PUB, expected_price_sompi=PRICE
    ).to_json_body()
    assert (
        named["merchant_pubkey"] == MERCHANT_PUB
        and named["expected_price_sompi"] == PRICE
    )
    assert verifies(named)
    # tampering with any signed field breaks it; the unsigned expected price does not
    for field, value in (
        ("slug", "other-slug"),
        ("funding_txid", "ab" * 32),
        ("output_index", 4),
        ("capacity_sompi", CAPACITY + 1),
        ("merchant_pubkey", "ab" * 32),
    ):
        assert not verifies({**named, field: value})
    assert verifies({**named, "expected_price_sompi": PRICE + 1})
    with pytest.raises(ChannelProtocolError, match="public key"):
        cp.ChannelOpenRequest.signed(
            kaspa.PrivateKey(
                "e7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef"
            ),
            **common,
        )


@pytest.mark.parametrize(
    "change",
    [
        {"slug": "bad\nslug"},
        {"slug": "Upper"},
        {"slug": "ab"},
        {"slug": "-abc"},
        {"funding_txid": "AB" * 32},
        {"funding_txid": "ab" * 31},
        {"buyer_pubkey": "zz" * 32},
        {"output_index": -1},
        {"output_index": True},
        {"capacity_sompi": 0},
        {"merchant_pubkey": "AB" * 32},
        {"merchant_pubkey": ""},
    ],
)
def test_open_message_rejects_ambiguous_or_malformed_fields(
    change: dict[str, Any],
) -> None:
    fields: dict[str, Any] = {
        "slug": SLUG,
        "funding_txid": FUNDING,
        "output_index": 0,
        "buyer_pubkey": BUYER_PUB,
        "capacity_sompi": CAPACITY,
        "merchant_pubkey": None,
        **change,
    }
    with pytest.raises(ChannelProtocolError):
        cp.channel_open_message(**fields)


# ------------------------------------------------------------------------------------- open (201)


async def test_open_posts_a_signed_request_with_the_params_price(env: Env) -> None:
    record = await env.buyer.open(SLUG, CAPACITY)
    (body,) = env.gw.open_bodies
    assert set(body) == {
        "slug",
        "funding_txid",
        "output_index",
        "buyer_pubkey",
        "capacity_sompi",
        "buyer_sig",
        "expected_price_sompi",
    }  # merchant_pubkey is not sent, so the signed last line is empty
    assert body["expected_price_sompi"] == PRICE and isinstance(
        body["expected_price_sompi"], int
    )
    assert body["funding_txid"] == record.funding_txid and body["slug"] == SLUG
    assert len(body["buyer_sig"]) == 128 and verifies(body)
    assert OPEN_REF.open_message(body).endswith(b"\n")
    assert record.status == "open"


async def test_open_rejects_an_invalid_slug_before_funding(env: Env) -> None:
    with pytest.raises(ConfigurationError, match="slug"):
        await env.buyer.open("Bad Slug", CAPACITY)
    assert env.chain.submitted == [] and env.gw.requests == []


@pytest.mark.parametrize(
    ("tweak", "match"),
    [
        ({"price_sompi": PRICE + 1}, "price_sompi"),
        ({"price_sompi": PRICE - 1}, "price_sompi"),
        ({"price_sompi": str(PRICE)}, "price_sompi"),  # not a strict integer
        ({"price_sompi": True}, "price_sompi"),
        ({"price_sompi": None}, "did not report"),
        ({"slug": "other-slug"}, "slug"),
        ({"slug": None}, "did not report"),
        ({"slug": None, "price_sompi": None}, "did not report"),
        ({"slug": 5}, "slug"),
    ],
)
async def test_a_201_that_differs_or_lacks_fields_stops_before_any_voucher(
    env: Env, tweak: dict[str, Any], match: str
) -> None:
    env.gw.open_tweak = tweak
    with pytest.raises(ChannelProtocolError, match=match):
        await env.buyer.open(SLUG, CAPACITY)
    (cid,) = ChannelStateStore(env.state_dir).list_ids()
    record = env.buyer.state(cid)
    assert record.status == "funded"  # recorded locally, never marked open
    with pytest.raises(ChannelStateError, match="funded"):
        await env.buyer.call(cid, "GET", URL)
    assert (
        voucher_requests(env) == []
        and record.last_sequence == 0
        and record.pending is None
    )
    # the funds are still recoverable: refund after the timeout
    env.chain.daa = record.open_daa + record.params.timeout_daa
    await env.buyer.refund(cid)
    assert env.buyer.state(cid).status == "refunded"


async def test_a_201_without_slug_and_price_fields_at_all_fails(env: Env) -> None:
    env.gw.open_tweak = {"slug": None, "price_sompi": None}
    with pytest.raises(ChannelProtocolError, match="slug and price_sompi"):
        await env.buyer.open(SLUG, CAPACITY)
    assert voucher_requests(env) == []


async def test_the_gateway_rejecting_the_expected_price_keeps_the_funded_record(
    env: Env,
) -> None:
    original = env.gw._open

    async def price_changed(request: Any) -> Any:
        env.gw.params = env.gw.params.model_copy(update={"price_sompi": PRICE * 2})
        return await original(request)

    env.gw._open = price_changed  # type: ignore[method-assign]
    with pytest.raises(ChannelProtocolError, match="price_mismatch"):
        await env.buyer.open(SLUG, CAPACITY)
    (cid,) = ChannelStateStore(env.state_dir).list_ids()
    assert env.buyer.state(cid).status == "funded" and env.gw.channels == {}
    assert voucher_requests(env) == []


async def test_a_bad_signature_is_refused_by_the_gateway_not_papered_over(
    env: Env,
) -> None:
    original = env.gw._open
    import httpx

    async def tamper(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        body["capacity_sompi"] += 1  # a body the buyer did not sign
        return await original(httpx.Request("POST", request.url, json=body))

    env.gw._open = tamper  # type: ignore[method-assign]
    with pytest.raises(ChannelProtocolError, match="bad_signature"):
        await env.buyer.open(SLUG, CAPACITY)
    assert voucher_requests(env) == []


# ------------------------------------------------------------------------------------- 409 channel_exists


async def register_twice(env: Env) -> str:
    """Open a channel, then register it again (recovery): the gateway answers 409 channel_exists."""
    record = await env.buyer.open(SLUG, CAPACITY)
    cid = record.covenant_id
    env.buyer._store.save(record.model_copy(update={"status": "funded"}))
    return cid


async def test_409_channel_exists_with_the_same_slug_and_price_is_success(
    env: Env,
) -> None:
    cid = await register_twice(env)
    record = await env.buyer.register(cid)
    assert record.status == "open"
    assert len(env.gw.open_bodies) == 2 and all(verifies(b) for b in env.gw.open_bodies)
    assert (await env.buyer.call(cid, "GET", URL)).status_code == 200


@pytest.mark.parametrize(
    ("tweak", "match"),
    [
        ({"slug": "other-slug"}, "slug"),
        ({"price_sompi": PRICE + 1}, "price_sompi"),
        ({"price_sompi": str(PRICE)}, "price_sompi"),
        ({"slug": None}, "did not report"),
        ({"price_sompi": None}, "did not report"),
        ({"slug": None, "price_sompi": None}, "did not report"),
    ],
)
async def test_409_channel_exists_for_another_slug_or_price_or_without_fields_fails(
    env: Env, tweak: dict[str, Any], match: str
) -> None:
    cid = await register_twice(env)
    env.gw.open_tweak = tweak
    with pytest.raises(ChannelProtocolError, match=match):
        await env.buyer.register(cid)
    assert env.buyer.state(cid).status == "funded"
    with pytest.raises(ChannelStateError, match="funded"):
        await env.buyer.call(cid, "GET", URL)
    assert voucher_requests(env) == []


async def test_a_bare_409_channel_exists_body_is_not_success(env: Env) -> None:
    import httpx

    cid = await register_twice(env)

    async def bare(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409, json={"error": "channel_exists", "message": "already registered"}
        )

    env.gw._open = bare  # type: ignore[method-assign]
    with pytest.raises(ChannelProtocolError, match="did not report"):
        await env.buyer.register(cid)
    other = httpx.Response(
        409, content=b"not json", headers={"content-type": "text/plain"}
    )

    async def not_json(request: httpx.Request) -> httpx.Response:
        return other

    env.gw._open = not_json  # type: ignore[method-assign]
    with pytest.raises(ChannelProtocolError):
        await env.buyer.register(cid)
    assert voucher_requests(env) == []


# ------------------------------------------------------------------------------------- register recovery


async def test_register_recovery_signs_the_open_request(env: Env) -> None:
    real_submit = env.chain.submit

    async def lying_submit(tx: object) -> str:
        await real_submit(tx)
        return "ee" * 32  # the node id differs: the funded channel is not registered

    env.chain.submit = lying_submit  # type: ignore[method-assign]
    with pytest.raises(Exception, match="kasgate-channel register"):
        await env.buyer.open(SLUG, CAPACITY)
    assert env.gw.open_bodies == []
    (cid,) = env.buyer._store.list_ids()
    env.chain.submit = real_submit  # type: ignore[method-assign]
    record = await env.buyer.register(cid)
    (body,) = env.gw.open_bodies
    assert record.status == "open" and verifies(body)
    # signed over the REPAIRED outpoint the recovery found on chain
    assert body["funding_txid"] == record.funding_txid != "ee" * 32
    assert body["expected_price_sompi"] == record.price_sompi == PRICE


async def test_register_recovery_also_checks_the_answer(env: Env) -> None:
    record = await env.buyer.open(SLUG, CAPACITY)
    env.gw.channels.clear()
    env.buyer._store.save(record.model_copy(update={"status": "funded"}))
    env.gw.open_tweak = {"price_sompi": PRICE + 5}
    with pytest.raises(ChannelProtocolError, match="price_sompi"):
        await env.buyer.register(record.covenant_id)
    assert env.buyer.state(record.covenant_id).status == "funded"
    assert voucher_requests(env) == []


# ------------------------------------------------------------------------------------- unchanged behaviour


async def test_max_spend_per_call_circuit_breaker_is_unchanged(tmp_path: Path) -> None:
    from kasgate_client import ChannelCapacityError

    env = Env(tmp_path, max_spend_per_call_kas="0.5")  # price 0.6 KAS > 0.5 KAS cap
    with pytest.raises(ChannelCapacityError, match="max_spend_per_call_kas"):
        await env.buyer.open(SLUG, CAPACITY)
    assert env.chain.submitted == [] and env.gw.open_bodies == []


def test_fake_gateway_and_chain_are_importable() -> None:
    assert FakeGateway is not None and FakeChain is not None
