"""Offline cross-network replay matrix (testnet-10 <-> mainnet, both directions) for the gateway.

Vectors: channel vouchers (gateway verifier), signed receipts (v1 + v2, on-chain + channel), webhooks (envelope,
signature, X-KasGate-Network header). The 402 challenge vector is covered in the SDK suites (Python + JS), where the
payer enforces it. Nothing here touches a database, Redis, a node or the network.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app import receipts, webhooks
from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels.voucher import (
    ChannelNetwork,
    ChannelParams,
    ChannelState,
    Voucher,
    VoucherError,
    VoucherVerifier,
    voucher_digest,
)
from app.config import Settings, get_settings
from app.schemas import WEBHOOK_NETWORK_HEADER
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX

TN10 = "kaspa:testnet-10"
MAINNET = "kaspa:mainnet"
DIRECTIONS = [(TN10, MAINNET), (MAINNET, TN10)]
SETTLED_AT = "2026-12-12T00:00:00.000Z"
HEX32 = "ab" * 32


def settings_for(network: str, *, origin: str = "http://gateway.test") -> Settings:
    """Test settings relabelled for the given network (model_copy: no live mainnet config is validated or used)."""
    return get_settings().model_copy(
        update={
            "kaspa_network": network,
            "public_base_url": origin,
            "receipt_signing_key": SecretStr(TEST_RECEIPT_SECRET_HEX),
        }
    )


def standard(network: str, *, version: receipts.ReceiptVersion | None = None) -> dict[str, Any]:
    receipt = receipts.sign_receipt(
        settings_for(network),
        endpoint_slug="kas-price",
        request_sha256=HEX32,
        response_sha256="cd" * 32,
        response_status=200,
        txid="ef" * 32,
        settled_at=SETTLED_AT,
        version=version,
    )
    assert receipt is not None
    return receipt


def channel(network: str, *, version: receipts.ReceiptVersion | None = None) -> dict[str, Any]:
    receipt = receipts.sign_channel_receipt(
        settings_for(network),
        endpoint_slug="kas-price",
        request_sha256=HEX32,
        response_sha256="cd" * 32,
        response_status=200,
        channel_id="12" * 32,
        sequence=3,
        settled_sompi=180_000_000,
        settled_at=SETTLED_AT,
        version=version,
    )
    assert receipt is not None
    return receipt


# --- 1. channel vouchers -------------------------------------------------------------------------------------------

BUYER_SECRET = bytes.fromhex("41" * 32)
CHANNEL_BYTE = {TN10: ChannelNetwork.TESTNET_10, MAINNET: ChannelNetwork.MAINNET}


def channel_params(network: str) -> ChannelParams:
    return ChannelParams(
        network=CHANNEL_BYTE[network],
        covenant_id=bytes.fromhex("ef" * 32),
        buyer_pubkey=public_key_from_secret(BUYER_SECRET),
        capacity_sompi=1_000_000_000,
        price_sompi=60_000_000,
    )


def signed_voucher(network: str) -> Voucher:
    digest = voucher_digest(CHANNEL_BYTE[network], bytes.fromhex("ef" * 32), 1, 60_000_000)
    return Voucher(sequence=1, settled_sompi=60_000_000, signature=sign_schnorr(digest, BUYER_SECRET, bytes(32)))


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_voucher_signed_on_one_network_is_rejected_on_the_other(origin: str, target: str) -> None:
    voucher = signed_voucher(origin)
    accepted = VoucherVerifier().verify(channel_params(origin), ChannelState(), voucher)
    assert accepted.highest_sequence == 1
    with pytest.raises(VoucherError) as exc:
        VoucherVerifier().verify(channel_params(target), ChannelState(), voucher)
    assert exc.value.code == "bad_signature"


def test_voucher_digests_match_the_sdk_vectors() -> None:
    """Same digests as kasgate_client.voucher_digest and the JS channelVoucherDigest (tests/cross-network.test.ts)."""
    cid = bytes.fromhex("ef" * 32)
    tn = voucher_digest(ChannelNetwork.TESTNET_10, cid, 3, 180_000_000).hex()
    mn = voucher_digest(ChannelNetwork.MAINNET, cid, 3, 180_000_000).hex()
    assert tn == "68e89ceb4d9b586ee87c4b42319ab53d159d5c7c57a22e9bb8fbda22ac2c8f61"
    assert mn == "9fcf1c3f069c401fd5fb08404269d5b597d9daeeb54df8de213d0c6940689c73"


# --- 2. signed receipts -------------------------------------------------------------------------------------------


def test_default_version_is_v1_on_testnet_and_v2_on_mainnet() -> None:
    assert receipts.default_receipt_version(settings_for(TN10)) == 1
    assert receipts.default_receipt_version(settings_for(MAINNET)) == 2
    assert standard(TN10)["scheme"] == "kasgate-receipt-v1"
    assert "network" not in standard(TN10)
    main = standard(MAINNET)
    assert main["scheme"] == "kasgate-receipt-v2"
    assert main["network"] == MAINNET
    assert main["gateway_origin"] == "http://gateway.test"


@pytest.mark.parametrize("make", [standard, channel])
@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_v2_receipt_verifies_only_on_its_own_network(make: Any, origin: str, target: str) -> None:
    receipt = make(origin, version=2)
    assert receipt["scheme"] == "kasgate-receipt-v2"
    assert receipts.verify_receipt(receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=origin) == receipt
    with pytest.raises(receipts.ReceiptVerificationError, match="differs from the expected network"):
        receipts.verify_receipt(receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=target)


@pytest.mark.parametrize("make", [standard, channel])
def test_v1_receipt_is_testnet_only(make: Any) -> None:
    receipt = make(TN10)
    assert receipt["scheme"] == "kasgate-receipt-v1"
    assert receipts.verify_receipt(receipt, pubkeys=[TEST_RECEIPT_PUBKEY_HEX], network=TN10) == receipt
    with pytest.raises(receipts.ReceiptVerificationError, match="valid on kaspa:testnet-10 only"):
        receipts.verify_receipt(receipt, pubkeys=[TEST_RECEIPT_PUBKEY_HEX], network=MAINNET)


@pytest.mark.parametrize("make", [standard, channel])
@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_rewriting_the_signed_network_breaks_the_signature(make: Any, origin: str, target: str) -> None:
    forged = {**make(origin, version=2), "network": target}
    with pytest.raises(receipts.ReceiptVerificationError, match="does not verify"):
        receipts.verify_receipt(forged, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=target)


def test_v1_relabelled_or_given_a_network_is_rejected() -> None:
    v1 = standard(TN10)
    with pytest.raises(receipts.ReceiptVerificationError, match="carries no network"):
        receipts.verify_receipt({**v1, "network": MAINNET}, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=MAINNET)
    relabelled = {**v1, "scheme": "kasgate-receipt-v2", "network": MAINNET}
    with pytest.raises(receipts.ReceiptVerificationError, match="does not verify"):
        receipts.verify_receipt(relabelled, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=MAINNET)


def test_gateway_origin_pin_and_unknown_inputs() -> None:
    receipt = standard(MAINNET)
    pinned = receipts.verify_receipt(
        receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=MAINNET, gateway_origin="http://gateway.test"
    )
    assert pinned["gateway_origin"] == "http://gateway.test"
    with pytest.raises(receipts.ReceiptVerificationError, match="gateway_origin"):
        receipts.verify_receipt(
            receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=MAINNET, gateway_origin="https://other.example"
        )
    with pytest.raises(receipts.ReceiptVerificationError, match="unsupported verifier network"):
        receipts.verify_receipt(receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network="kaspa:testnet-11")
    with pytest.raises(receipts.ReceiptVerificationError, match="trusted"):
        receipts.verify_receipt(receipt, pubkeys="00" * 32, network=MAINNET)
    moved = {**receipt, "gateway_origin": "https://other.example"}
    with pytest.raises(receipts.ReceiptVerificationError, match="does not verify"):
        receipts.verify_receipt(moved, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network=MAINNET)


def test_v2_tag_differs_from_v1_tag() -> None:
    fields = {k: v for k, v in standard(MAINNET).items() if k != "gateway_signature"}
    v1_style = receipts.receipt_digest({**fields, "scheme": "kasgate-receipt-v1"})
    assert receipts.receipt_digest(fields) != v1_style
    assert receipts.receipt_tag("kasgate-receipt-v2") == "KasGate-Receipt-v2"
    assert receipts.receipt_tag("kasgate-receipt-v1") == "KasGate-Receipt-v1"


# --- 3. webhooks --------------------------------------------------------------------------------------------------

SECRET = "whsec_" + "a" * 43
NOW = 1_800_000_000


def delivery(network: str, **override: Any) -> tuple[bytes, str]:
    envelope = webhooks.delivery_envelope(
        {"id": "evt_" + "0" * 32, "type": "payment.settled", "data": {"txid": HEX32}}, settings_for(network)
    )
    envelope.update(override)
    body = webhooks.canonical_body(envelope)
    return body, webhooks.signature_header(SECRET, NOW, body)


@pytest.mark.parametrize(("network", "livemode"), [(TN10, False), (MAINNET, True)])
def test_envelope_carries_network_and_livemode(network: str, livemode: bool) -> None:
    assert webhooks.network_fields(settings_for(network)) == {"network": network, "livemode": livemode}
    body, _ = delivery(network)
    assert json.loads(body)["network"] == network
    assert json.loads(body)["livemode"] is livemode


def test_delivery_envelope_backfills_legacy_rows_only() -> None:
    legacy = {"id": "evt_1", "type": "payment.settled", "data": {}}
    assert webhooks.delivery_envelope(legacy, settings_for(MAINNET))["livemode"] is True
    stored = {**legacy, "network": TN10, "livemode": False}
    assert webhooks.delivery_envelope(stored, settings_for(MAINNET)) == stored


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_webhook_from_one_network_is_rejected_on_the_other(origin: str, target: str) -> None:
    body, header = delivery(origin)
    ok = webhooks.verify_signature(SECRET, header, body, now=NOW, expected_network=origin, network_header=origin)
    assert ok
    # Without a network expectation the signature alone still verifies (backward compatible receivers).
    assert webhooks.verify_signature(SECRET, header, body, now=NOW)
    for header_value in (origin, target, None):
        assert not webhooks.verify_signature(
            SECRET, header, body, now=NOW, expected_network=target, network_header=header_value
        )


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_header_body_mismatch_and_wrong_livemode_are_rejected(origin: str, target: str) -> None:
    body, header = delivery(origin)
    # A relabelled header (body still says origin) is refused.
    assert not webhooks.network_matches(body, target, target)
    assert not webhooks.verify_signature(SECRET, header, body, now=NOW, expected_network=origin, network_header=target)
    # A correctly signed body whose livemode lies about the network is refused.
    lying, lying_header = delivery(origin, livemode=origin != MAINNET)
    assert webhooks.verify_signature(SECRET, lying_header, lying, now=NOW)
    assert not webhooks.verify_signature(
        SECRET, lying_header, lying, now=NOW, expected_network=origin, network_header=origin
    )
    # A body that moved networks but kept its signature fails the HMAC.
    moved = webhooks.canonical_body({**json.loads(body), "network": target, "livemode": target == MAINNET})
    assert webhooks.network_matches(moved, target, target)
    assert not webhooks.verify_signature(SECRET, header, moved, now=NOW, expected_network=target, network_header=target)


def test_network_matches_refuses_malformed_bodies() -> None:
    assert not webhooks.network_matches(b"not json", TN10, TN10)
    assert not webhooks.network_matches(b"[]", TN10, TN10)
    assert not webhooks.network_matches(webhooks.canonical_body({"network": TN10}), TN10, TN10)
    assert not webhooks.network_matches(webhooks.canonical_body({"network": TN10, "livemode": 0}), TN10, TN10)
    testnet11 = "kaspa:testnet-11"
    body = webhooks.canonical_body({"network": testnet11, "livemode": False})
    assert not webhooks.network_matches(body, testnet11, testnet11)


@pytest.mark.parametrize("network", [TN10, MAINNET])
async def test_every_delivery_carries_the_network_header(network: str) -> None:
    seen: list[httpx.Request] = []

    def receiver(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = settings_for(network)
    claimed = webhooks.ClaimedDelivery(
        id=uuid.uuid4(),
        attempts=0,
        webhook_id=uuid.uuid4(),
        url="https://receiver.test/hook",
        secret_encrypted=webhooks.encrypt_secrets(webhooks.WebhookSecrets(current=SECRET)),
        webhook_active=True,
        event_id="evt_" + "1" * 32,
        event_type="payment.settled",
        payload={"id": "evt_" + "1" * 32, "type": "payment.settled", "data": {}},  # a legacy row without network
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        result = await webhooks.attempt(client, claimed, settings)
    assert result.ok
    (request,) = seen
    assert request.headers[WEBHOOK_NETWORK_HEADER] == network
    body = request.content
    assert json.loads(body)["network"] == network
    assert json.loads(body)["livemode"] is (network == MAINNET)
    signature = request.headers[webhooks.WEBHOOK_SIGNATURE_HEADER]
    assert webhooks.verify_signature(
        SECRET, signature, body, expected_network=network, network_header=request.headers[WEBHOOK_NETWORK_HEADER]
    )
    other = MAINNET if network == TN10 else TN10
    assert not webhooks.verify_signature(SECRET, signature, body, expected_network=other, network_header=other)
