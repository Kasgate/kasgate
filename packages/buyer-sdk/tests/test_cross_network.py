"""Offline cross-network replay matrix (testnet-10 <-> mainnet, both directions) for the Python SDK.

Every vector is produced by the real counterpart (the gateway's receipt signer, webhook envelope + signer and voucher
digest; the SDK's own channel helpers) and checked with the SDK verifier on the right and the wrong network:
1. channel vouchers / open signatures / params, 2. signed receipts (v1 + v2, on-chain + channel), 3. webhooks,
4. the 402 challenge and the payment builder. Nothing touches a node, a gateway or the network.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import kaspa
import pytest
from app import receipts as gw_receipts
from app import webhooks as gw_webhooks
from app.channels.voucher import ChannelNetwork
from app.channels.voucher import voucher_digest as gw_voucher_digest
from app.config import Settings, get_settings
from channels_support import gateway_params
from conftest import (
    MERCHANT_KEY,
    PAYER_KEY,
    TREASURY_KEY,
    address_of,
    challenge,
    make_utxo,
)
from pydantic import SecretStr

import kasgate_client as sdk
import kasgate_client.channel_protocol as cp
from kasgate_client import ChannelNetworkError, ChannelParams, Voucher
from kasgate_client.challenge import validate_challenge
from kasgate_client.receipt import verify_receipt
from kasgate_client.transaction import build_payment_transaction
from kasgate_client.trials import WEBHOOK_NETWORK_HEADER, verify_webhook_signature

TN10 = "kaspa:testnet-10"
MAINNET = "kaspa:mainnet"
DIRECTIONS = [(TN10, MAINNET), (MAINNET, TN10)]
CHANNEL_NET = {TN10: "testnet-10", MAINNET: "mainnet"}
NETWORK_TYPE = {TN10: "testnet", MAINNET: "mainnet"}
RECEIPT_SECRET = "0000000000000000000000000000000000000000000000000000000000000003"
RECEIPT_PUB = "f9308a019258c31049344f85f89d5229b531c845836f99b08601f113bce036f9"
BUYER = kaspa.PrivateKey("41" * 32)
BUYER_PUB = cp.xonly_pubkey_hex(BUYER)
COVENANT = "ef" * 32


def gw_settings(network: str) -> Settings:
    return get_settings().model_copy(
        update={
            "kaspa_network": network,
            "public_base_url": "https://gw.kasgate.example",
            "receipt_signing_key": SecretStr(RECEIPT_SECRET),
        }
    )


# --- 1. channel vouchers, open signatures and params -----------------------------------------------------------


def voucher_on(network: str) -> Voucher:
    digest = cp.voucher_digest(bytes.fromhex(COVENANT), 3, 180_000_000, cp.network_byte(CHANNEL_NET[network]))
    return Voucher(covenant_id=COVENANT, sequence=3, settled_sompi=180_000_000, sig=cp.sign_digest_bip340(digest, BUYER).hex())


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_voucher_signed_on_one_network_never_verifies_on_the_other(origin: str, target: str) -> None:
    voucher = voucher_on(origin)
    assert cp.verify_voucher(voucher, BUYER_PUB, network=CHANNEL_NET[origin], allow_mainnet=True)
    assert not cp.verify_voucher(voucher, BUYER_PUB, network=CHANNEL_NET[target], allow_mainnet=True)


def test_voucher_digest_matches_the_gateway_and_js_vectors() -> None:
    cid = bytes.fromhex(COVENANT)
    for name, gw_net, expected in [
        ("testnet-10", ChannelNetwork.TESTNET_10, "68e89ceb4d9b586ee87c4b42319ab53d159d5c7c57a22e9bb8fbda22ac2c8f61"),
        ("mainnet", ChannelNetwork.MAINNET, "9fcf1c3f069c401fd5fb08404269d5b597d9daeeb54df8de213d0c6940689c73"),
    ]:
        ours = cp.voucher_digest(cid, 3, 180_000_000, cp.network_byte(name))
        assert ours == gw_voucher_digest(gw_net, cid, 3, 180_000_000)
        assert ours.hex() == expected


def test_mainnet_voucher_checks_fail_closed_without_the_opt_in() -> None:
    voucher = voucher_on(MAINNET)
    with pytest.raises(ChannelNetworkError, match="opt-in"):
        cp.verify_voucher(voucher, BUYER_PUB, network="mainnet")
    assert not cp.verify_voucher(voucher, BUYER_PUB)  # default network is testnet-10
    with pytest.raises(ChannelNetworkError):
        cp.resolve_network("mainnet")
    assert cp.resolve_network("kaspa:mainnet", allow_mainnet=True) == "mainnet"


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_open_signature_is_bound_to_the_network(origin: str, target: str) -> None:
    args: tuple[Any, ...] = ("kas-price", "ab" * 32, 0, BUYER_PUB, 600_000_000, "12" * 32)
    signed = cp.channel_open_digest(*args, network=CHANNEL_NET[origin])
    other = cp.channel_open_digest(*args, network=CHANNEL_NET[target])
    sig = cp.sign_digest_bip340(signed, BUYER)
    assert sdk.receipt.schnorr_verify(bytes.fromhex(BUYER_PUB), signed, sig)
    assert not sdk.receipt.schnorr_verify(bytes.fromhex(BUYER_PUB), other, sig)


def params_on(network: str, treasury_network: str | None = None) -> ChannelParams:
    body = gateway_params().model_dump(mode="json")
    treasury = address_of(TREASURY_KEY, NETWORK_TYPE[treasury_network or network])
    return ChannelParams.model_validate({**body, "network": CHANNEL_NET[network], "treasury_address": treasury})


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_params_for_one_network_are_refused_on_the_other(origin: str, target: str) -> None:
    cp.verify_params(params_on(origin), network=CHANNEL_NET[origin], allow_mainnet=True)
    with pytest.raises(ChannelNetworkError):
        cp.verify_params(params_on(origin), network=CHANNEL_NET[target], allow_mainnet=True)
    with pytest.raises((ChannelNetworkError, sdk.ChannelProtocolError)):
        cp.verify_params(params_on(origin, target), allow_mainnet=True)


def test_the_covenant_binds_the_network() -> None:
    tn = cp.channel_address(params_on(TN10), BUYER_PUB)
    mn = cp.channel_address(params_on(MAINNET), BUYER_PUB, allow_mainnet=True)
    assert tn.startswith("kaspatest:p")
    assert mn.startswith("kaspa:p")
    assert tn.split(":")[1] != mn.split(":")[1]
    with pytest.raises(ChannelNetworkError, match="opt-in"):
        cp.channel_address(params_on(MAINNET), BUYER_PUB)


# --- 2. signed receipts (signed by the gateway, verified by the SDK) -----------------------------------------------

BODY = b'{"ok":true}'
REQUEST = ("POST", "/p/kas-price?q=1", b'{"q":1}')
REQUEST_SHA = gw_receipts.request_fingerprint(REQUEST[0], REQUEST[1], hashlib.sha256(REQUEST[2]).hexdigest())


def gw_standard(network: str, version: gw_receipts.ReceiptVersion | None = None) -> dict[str, Any]:
    receipt = gw_receipts.sign_receipt(
        gw_settings(network),
        endpoint_slug="kas-price",
        request_sha256=REQUEST_SHA,
        response_sha256=hashlib.sha256(BODY).hexdigest(),
        response_status=200,
        txid="cd" * 32,
        version=version,
    )
    assert receipt is not None
    return receipt


def gw_channel(network: str, version: gw_receipts.ReceiptVersion | None = None) -> dict[str, Any]:
    receipt = gw_receipts.sign_channel_receipt(
        gw_settings(network),
        endpoint_slug="kas-price",
        request_sha256=REQUEST_SHA,
        response_sha256=hashlib.sha256(BODY).hexdigest(),
        response_status=200,
        channel_id=COVENANT,
        sequence=3,
        settled_sompi=180_000_000,
        version=version,
    )
    assert receipt is not None
    return receipt


def sdk_verify(receipt: dict[str, Any], network: str, **extra: Any) -> Any:
    if receipt.get("payment_kind") == "channel":
        extra = {
            "channel_id": COVENANT,
            "sequence": 3,
            "settled_sompi": 180_000_000,
            "request_method": REQUEST[0],
            "request_target": REQUEST[1],
            "request_body": REQUEST[2],
            **extra,
        }
    return verify_receipt(json.dumps(receipt), BODY, RECEIPT_PUB, network=network, **extra)


@pytest.mark.parametrize("make", [gw_standard, gw_channel])
@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_v2_receipt_verifies_only_on_its_network(make: Any, origin: str, target: str) -> None:
    receipt = make(origin, 2)
    assert sdk_verify(receipt, origin).network == origin
    with pytest.raises(sdk.ReceiptInvalid, match="differs from the expected network"):
        sdk_verify(receipt, target)


@pytest.mark.parametrize("make", [gw_standard, gw_channel])
def test_v1_receipt_is_valid_on_testnet_only(make: Any) -> None:
    receipt = make(TN10)
    assert receipt["scheme"] == "kasgate-receipt-v1"
    assert sdk_verify(receipt, TN10).scheme == "kasgate-receipt-v1"
    with pytest.raises(sdk.ReceiptInvalid, match="valid on kaspa:testnet-10 only"):
        sdk_verify(receipt, MAINNET)


@pytest.mark.parametrize("make", [gw_standard, gw_channel])
@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_rewritten_network_or_origin_breaks_the_signature(make: Any, origin: str, target: str) -> None:
    receipt = make(origin, 2)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**receipt, "network": target}, target)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**receipt, "gateway_origin": "https://evil.example"}, origin)


def test_gateway_origin_pin_and_v1_relabels() -> None:
    receipt = gw_standard(MAINNET)
    assert receipt["scheme"] == "kasgate-receipt-v2"  # mainnet default
    assert sdk_verify(receipt, MAINNET, gateway_origin="https://gw.kasgate.example").gateway_origin == (
        "https://gw.kasgate.example"
    )
    with pytest.raises(sdk.ReceiptInvalid, match="gateway_origin"):
        sdk_verify(receipt, MAINNET, gateway_origin="https://other.example")
    v1 = gw_standard(TN10)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**v1, "network": MAINNET}, MAINNET)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**v1, "scheme": "kasgate-receipt-v2", "network": MAINNET}, MAINNET)


# --- 3. webhooks (gateway envelope + signer, SDK verifier) --------------------------------------------------------

SECRET = "whsec_" + "b" * 43
NOW = 1_800_000_000


def gw_delivery(network: str, **override: Any) -> tuple[bytes, str]:
    envelope = gw_webhooks.delivery_envelope(
        {"id": "evt_" + "0" * 32, "type": "payment.settled", "data": {}}, gw_settings(network)
    )
    envelope.update(override)
    body = gw_webhooks.canonical_body(envelope)
    return body, gw_webhooks.signature_header(SECRET, NOW, body)


def test_sdk_and_gateway_agree_on_the_header_name() -> None:
    from app.schemas import WEBHOOK_NETWORK_HEADER as GW_HEADER

    assert WEBHOOK_NETWORK_HEADER == GW_HEADER == "X-KasGate-Network"


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_webhook_for_one_network_is_rejected_on_the_other(origin: str, target: str) -> None:
    body, header = gw_delivery(origin)
    assert verify_webhook_signature(SECRET, header, body, now=NOW, expected_network=origin, network_header=origin)
    assert verify_webhook_signature(SECRET, header, body, now=NOW)  # no expectation: signature only (compatible)
    for network_header in (target, origin, None):
        assert not verify_webhook_signature(
            SECRET, header, body, now=NOW, expected_network=target, network_header=network_header
        )
    # header / body mismatch on the right expected network
    assert not verify_webhook_signature(SECRET, header, body, now=NOW, expected_network=origin, network_header=target)


@pytest.mark.parametrize("network", [TN10, MAINNET])
def test_webhook_with_a_lying_livemode_is_rejected(network: str) -> None:
    body, header = gw_delivery(network, livemode=network != MAINNET)
    assert verify_webhook_signature(SECRET, header, body, now=NOW)
    assert not verify_webhook_signature(
        SECRET, header, body, now=NOW, expected_network=network, network_header=network
    )


# --- 4. 402 challenge and payment -----------------------------------------------------------------------------------


def on(network: str, key: str) -> str:
    return address_of(key, NETWORK_TYPE[network])


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_challenge_for_one_network_is_refused_by_a_payer_on_the_other(origin: str, target: str) -> None:
    offer = challenge(network=origin, pay_to=on(origin, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY))
    validate_challenge(offer, network=origin, cap_sompi=10**12)
    with pytest.raises(sdk.NetworkMismatchError):
        validate_challenge(offer, network=target, cap_sompi=10**12)
    mixed = challenge(network=origin, pay_to=on(target, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY))
    with pytest.raises(sdk.NetworkMismatchError):
        validate_challenge(mixed, network=origin, cap_sompi=10**12)


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_payment_builder_never_pays_across_networks(origin: str, target: str) -> None:
    base: dict[str, Any] = {
        "private_key": kaspa.PrivateKey(PAYER_KEY),
        "network": origin,
        "utxo_entries": [make_utxo(0, 500 * 100_000_000, address=on(origin, PAYER_KEY))],
        "max_network_fee_sompi": sdk.DEFAULT_MAX_NETWORK_FEE_SOMPI,
        "payload": sdk.payment_payload("0123456789abcdef" * 2),
        "merchant_sompi": 40_000_000,
        "fee_sompi": 20_000_000,
    }
    built = build_payment_transaction(**base, pay_to=on(origin, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY))
    assert built.merchant_sompi == 40_000_000
    for pay_to, fee_to in [
        (on(target, MERCHANT_KEY), on(origin, TREASURY_KEY)),
        (on(origin, MERCHANT_KEY), on(target, TREASURY_KEY)),
    ]:
        with pytest.raises(sdk.TransactionBuildError, match="not on the payer's network"):
            build_payment_transaction(**base, pay_to=pay_to, fee_to=fee_to)
    with pytest.raises(sdk.TransactionBuildError, match="unsupported network"):
        build_payment_transaction(**{**base, "network": "kaspa:testnet-11"}, pay_to=on(origin, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY))


@pytest.mark.parametrize("network", [TN10, MAINNET])
def test_client_wallet_address_follows_its_network(network: str) -> None:
    client = sdk.KasGateClient(PAYER_KEY, network=network, utxo_provider=lambda address: [])
    assert client.address == on(network, PAYER_KEY)
