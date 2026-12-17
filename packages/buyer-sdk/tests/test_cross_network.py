"""Offline cross-network replay matrix (testnet-10 <-> mainnet, both directions) for the Python SDK.

Self-contained: only kasgate_client and its own dependencies (no apps/gateway import; the isolated Buyer SDK CI
environment has no gateway dependencies). The vectors are minted here exactly as the gateway mints them: signed
v1 / v2 receipts (on-chain + channel) with the SDK's JCS + tagged hash and its BIP-340 signer, webhook envelopes
signed with HMAC-SHA256 over "<t>.<body>", and pinned gateway voucher digests. They are checked with the SDK verifier
on the right and the wrong network:
1. channel vouchers / open signatures / params, 2. signed receipts (v1 + v2, on-chain + channel), 3. webhooks,
4. the 402 challenge and the payment builder. Nothing touches a node, a gateway or the network.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import kaspa
import pytest
from conftest import (
    MERCHANT_KEY,
    PAYER_KEY,
    PRICE,
    TREASURY_KEY,
    address_of,
    challenge,
    make_utxo,
)

import kasgate_client as sdk
import kasgate_client.channel_protocol as cp
from kasgate_client import ChannelNetworkError, ChannelParams, Voucher
from kasgate_client.challenge import validate_challenge
from kasgate_client.receipt import (
    RECEIPT_TAGS,
    SCHEME,
    SCHEME_V2,
    jcs_dumps,
    request_sha256,
    tagged_hash,
    verify_receipt,
)
from kasgate_client.transaction import build_payment_transaction
from kasgate_client.trials import (
    WEBHOOK_NETWORK_HEADER,
    compute_webhook_signature,
    verify_webhook_signature,
)

TN10 = "kaspa:testnet-10"
MAINNET = "kaspa:mainnet"
DIRECTIONS = [(TN10, MAINNET), (MAINNET, TN10)]
CHANNEL_NET = {TN10: "testnet-10", MAINNET: "mainnet"}
NETWORK_TYPE = {TN10: "testnet", MAINNET: "mainnet"}
RECEIPT_SECRET = (
    "7f" * 32
)  # TEST-ONLY key of the gateway-signed JS vector receipt-v2-cross-network.json
RECEIPT_PUB = "142715675faf8da1ecc4d51e0b9e539fa0d52fdd96ed60dbe99adb15d6b05ad9"
RECEIPT_KEY = kaspa.PrivateKey(RECEIPT_SECRET)
SETTLED_AT = "2026-12-12T00:00:00.000Z"
GATEWAY_ORIGIN = "https://gw.kasgate.example"
BUYER = kaspa.PrivateKey("41" * 32)
BUYER_PUB = cp.xonly_pubkey_hex(BUYER)
MERCHANT_PUB = cp.xonly_pubkey_hex(kaspa.PrivateKey("52" * 32))
COVENANT = "ef" * 32

# Gateway-signed receipts shared with the JS suite: every locally minted receipt must reproduce them byte for byte.
GW_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "js-client"
        / "tests"
        / "vectors"
        / "receipt-v2-cross-network.json"
    ).read_text()
)


# --- 1. channel vouchers, open signatures and params -----------------------------------------------------------


def voucher_on(network: str) -> Voucher:
    digest = cp.voucher_digest(
        bytes.fromhex(COVENANT), 3, 180_000_000, cp.network_byte(CHANNEL_NET[network])
    )
    return Voucher(
        covenant_id=COVENANT,
        sequence=3,
        settled_sompi=180_000_000,
        sig=cp.sign_digest_bip340(digest, BUYER).hex(),
    )


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_voucher_signed_on_one_network_never_verifies_on_the_other(
    origin: str, target: str
) -> None:
    voucher = voucher_on(origin)
    assert cp.verify_voucher(
        voucher, BUYER_PUB, network=CHANNEL_NET[origin], allow_mainnet=True
    )
    assert not cp.verify_voucher(
        voucher, BUYER_PUB, network=CHANNEL_NET[target], allow_mainnet=True
    )


def test_voucher_digest_matches_the_gateway_and_js_vectors() -> None:
    """Pinned digests of apps/gateway app.channels.voucher.voucher_digest (also pinned by the JS suite)."""
    cid = bytes.fromhex(COVENANT)
    for name, expected in [
        (
            "testnet-10",
            "68e89ceb4d9b586ee87c4b42319ab53d159d5c7c57a22e9bb8fbda22ac2c8f61",
        ),
        ("mainnet", "9fcf1c3f069c401fd5fb08404269d5b597d9daeeb54df8de213d0c6940689c73"),
    ]:
        assert (
            cp.voucher_digest(cid, 3, 180_000_000, cp.network_byte(name)).hex()
            == expected
        )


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
    args: tuple[Any, ...] = (
        "kas-price",
        "ab" * 32,
        0,
        BUYER_PUB,
        600_000_000,
        "12" * 32,
    )
    signed = cp.channel_open_digest(*args, network=CHANNEL_NET[origin])
    other = cp.channel_open_digest(*args, network=CHANNEL_NET[target])
    sig = cp.sign_digest_bip340(signed, BUYER)
    assert sdk.receipt.schnorr_verify(bytes.fromhex(BUYER_PUB), signed, sig)
    assert not sdk.receipt.schnorr_verify(bytes.fromhex(BUYER_PUB), other, sig)


def params_on(network: str, treasury_network: str | None = None) -> ChannelParams:
    body: dict[str, Any] = {
        "network": CHANNEL_NET[network],
        "merchant_pubkey": MERCHANT_PUB,
        "treasury_address": address_of(
            TREASURY_KEY, NETWORK_TYPE[treasury_network or network]
        ),
        "timeout_daa": cp.TIMEOUT_DAA,
        "min_capacity_sompi": 100_000_000,
        "max_miner_fee_sompi": cp.MAX_MINER_FEE_SOMPI,
        "price_sompi": 60_000_000,
        "source_sha256": cp.SOURCE_SHA256,
        "compiler_version": cp.COMPILER_VERSION,
        "voucher_tag": cp.VOUCHER_TAG,
    }
    return ChannelParams.model_validate(body)


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_params_for_one_network_are_refused_on_the_other(
    origin: str, target: str
) -> None:
    cp.verify_params(params_on(origin), network=CHANNEL_NET[origin], allow_mainnet=True)
    with pytest.raises(ChannelNetworkError):
        cp.verify_params(
            params_on(origin), network=CHANNEL_NET[target], allow_mainnet=True
        )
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


# --- 2. signed receipts (minted like the gateway, verified by the SDK) ------------------------------------------

BODY = b'{"ok":true}'
REQUEST = ("POST", "/p/kas-price?q=1", b'{"q":1}')


def sign_receipt_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Attach gateway_signature = BIP-340 over tagged_hash(scheme tag, JCS(fields)), as apps/gateway receipts.py."""
    digest = tagged_hash(RECEIPT_TAGS[fields["scheme"]], jcs_dumps(fields))
    return {
        **fields,
        "gateway_signature": cp.sign_digest_bip340(digest, RECEIPT_KEY).hex(),
    }


def mint(network: str, *, channel: bool, version: int | None) -> dict[str, Any]:
    """Gateway semantics: default version 1 on testnet-10, 2 elsewhere; v2 signs network + gateway_origin."""
    chosen = (1 if network == TN10 else 2) if version is None else version
    fields: dict[str, Any] = {
        "endpoint_slug": "kas-price",
        "key_id": cp.xonly_pubkey_hex(RECEIPT_KEY),
        "request_sha256": request_sha256(REQUEST[0], REQUEST[1], REQUEST[2]),
        "response_sha256": hashlib.sha256(BODY).hexdigest(),
        "response_status": 200,
        "scheme": SCHEME if chosen == 1 else SCHEME_V2,
        "settled_at": SETTLED_AT,
    }
    if channel:
        fields.update(
            channel_id=COVENANT,
            payment_kind="channel",
            sequence=3,
            settled_sompi=180_000_000,
        )
    else:
        fields["txid"] = "cd" * 32
    if chosen == 2:
        fields.update(network=network, gateway_origin=GATEWAY_ORIGIN)
    return sign_receipt_fields(fields)


def gw_standard(network: str, version: int | None = None) -> dict[str, Any]:
    return mint(network, channel=False, version=version)


def gw_channel(network: str, version: int | None = None) -> dict[str, Any]:
    return mint(network, channel=True, version=version)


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
    return verify_receipt(
        json.dumps(receipt), BODY, RECEIPT_PUB, network=network, **extra
    )


def test_minted_receipts_reproduce_the_gateway_signed_vectors() -> None:
    assert GW_VECTORS["pubkey"] == cp.xonly_pubkey_hex(RECEIPT_KEY)
    body = GW_VECTORS["body"].encode()
    req = GW_VECTORS["request"]
    key = cp.xonly_pubkey_hex(RECEIPT_KEY)
    for name, receipt in GW_VECTORS["receipts"].items():
        fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
        assert fields["key_id"] == key
        assert fields["response_sha256"] == hashlib.sha256(body).hexdigest()
        assert fields["request_sha256"] == request_sha256(
            req["method"], req["target"], req["body"].encode()
        )
        # Same JCS, scheme tag and BIP-340 digest; the signature bytes may differ (the signer picks the nonce),
        # so both signatures must verify under the gateway key over the same digest.
        digest = tagged_hash(RECEIPT_TAGS[fields["scheme"]], jcs_dumps(fields))
        for signature in (
            receipt["gateway_signature"],
            sign_receipt_fields(fields)["gateway_signature"],
        ):
            assert sdk.receipt.schnorr_verify(
                bytes.fromhex(key), digest, bytes.fromhex(signature)
            ), name
        verified = verify_receipt(
            json.dumps(receipt),
            body,
            GW_VECTORS["pubkey"],
            network=fields.get("network", TN10),
            **(
                {
                    "channel_id": COVENANT,
                    "sequence": 3,
                    "settled_sompi": 180_000_000,
                    "request_method": req["method"],
                    "request_target": req["target"],
                    "request_body": req["body"].encode(),
                }
                if "channel" in name
                else {}
            ),
        )
        assert verified.scheme == fields["scheme"], name


@pytest.mark.parametrize("make", [gw_standard, gw_channel])
@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_v2_receipt_verifies_only_on_its_network(
    make: Any, origin: str, target: str
) -> None:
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
def test_rewritten_network_or_origin_breaks_the_signature(
    make: Any, origin: str, target: str
) -> None:
    receipt = make(origin, 2)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**receipt, "network": target}, target)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**receipt, "gateway_origin": "https://evil.example"}, origin)


def test_gateway_origin_pin_and_v1_relabels() -> None:
    receipt = gw_standard(MAINNET)
    assert receipt["scheme"] == "kasgate-receipt-v2"  # mainnet default
    assert (
        sdk_verify(receipt, MAINNET, gateway_origin=GATEWAY_ORIGIN).gateway_origin
        == GATEWAY_ORIGIN
    )
    with pytest.raises(sdk.ReceiptInvalid, match="gateway_origin"):
        sdk_verify(receipt, MAINNET, gateway_origin="https://other.example")
    v1 = gw_standard(TN10)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**v1, "network": MAINNET}, MAINNET)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk_verify({**v1, "scheme": "kasgate-receipt-v2", "network": MAINNET}, MAINNET)


# --- 3. webhooks (envelope + signature minted like the gateway, SDK verifier) ---------------------------------------

SECRET = "whsec_" + "b" * 43
NOW = 1_800_000_000


def gw_delivery(network: str, **override: Any) -> tuple[bytes, str]:
    envelope: dict[str, Any] = {
        "id": "evt_" + "0" * 32,
        "type": "payment.settled",
        "api_version": "2.12",
        "data": {},
        "network": network,
        "livemode": network == MAINNET,
    }
    envelope.update(override)
    body = json.dumps(
        envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return body, f"t={NOW},v1={compute_webhook_signature(SECRET, NOW, body)}"


def test_webhook_header_name() -> None:
    assert WEBHOOK_NETWORK_HEADER == "X-KasGate-Network"


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_webhook_for_one_network_is_rejected_on_the_other(
    origin: str, target: str
) -> None:
    body, header = gw_delivery(origin)
    assert verify_webhook_signature(
        SECRET, header, body, now=NOW, expected_network=origin, network_header=origin
    )
    assert verify_webhook_signature(
        SECRET, header, body, now=NOW
    )  # no expectation: signature only (compatible)
    for network_header in (target, origin, None):
        assert not verify_webhook_signature(
            SECRET,
            header,
            body,
            now=NOW,
            expected_network=target,
            network_header=network_header,
        )
    # header / body mismatch on the right expected network
    assert not verify_webhook_signature(
        SECRET, header, body, now=NOW, expected_network=origin, network_header=target
    )


@pytest.mark.parametrize("network", [TN10, MAINNET])
def test_webhook_with_a_lying_livemode_is_rejected(network: str) -> None:
    body, header = gw_delivery(network, livemode=network != MAINNET)
    assert verify_webhook_signature(SECRET, header, body, now=NOW)
    assert not verify_webhook_signature(
        SECRET, header, body, now=NOW, expected_network=network, network_header=network
    )


def test_webhook_body_moved_to_the_other_network_fails_the_hmac() -> None:
    _body, header = gw_delivery(TN10)
    moved, _ = gw_delivery(MAINNET)
    assert not verify_webhook_signature(
        SECRET, header, moved, now=NOW, expected_network=MAINNET, network_header=MAINNET
    )


# --- 4. 402 challenge and payment -----------------------------------------------------------------------------------


def on(network: str, key: str) -> str:
    return address_of(key, NETWORK_TYPE[network])


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_challenge_for_one_network_is_refused_by_a_payer_on_the_other(
    origin: str, target: str
) -> None:
    # Mainnet is v2-only (fee schedule v2): its challenges advertise feeVersion 2 at 100 bps.
    v2: dict[str, Any] = (
        {"fee_amount": max(-(-PRICE * 100 // 10_000), 20_000_000), "extra": {"feeVersion": 2, "feeBps": 100}}
        if origin == "kaspa:mainnet"
        else {}
    )
    offer = challenge(
        network=origin, pay_to=on(origin, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY), **v2
    )
    validate_challenge(offer, network=origin, cap_sompi=10**12)
    with pytest.raises(sdk.NetworkMismatchError):
        validate_challenge(offer, network=target, cap_sompi=10**12)
    mixed = challenge(
        network=origin, pay_to=on(target, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY), **v2
    )
    with pytest.raises(sdk.NetworkMismatchError):
        validate_challenge(mixed, network=origin, cap_sompi=10**12)


@pytest.mark.parametrize(("origin", "target"), DIRECTIONS)
def test_payment_builder_never_pays_across_networks(origin: str, target: str) -> None:
    base: dict[str, Any] = {
        "private_key": kaspa.PrivateKey(PAYER_KEY),
        "network": origin,
        "utxo_entries": [
            make_utxo(0, 500 * 100_000_000, address=on(origin, PAYER_KEY))
        ],
        "max_network_fee_sompi": sdk.DEFAULT_MAX_NETWORK_FEE_SOMPI,
        "payload": sdk.payment_payload("0123456789abcdef" * 2),
        "merchant_sompi": 40_000_000,
        "fee_sompi": 20_000_000,
    }
    built = build_payment_transaction(
        **base, pay_to=on(origin, MERCHANT_KEY), fee_to=on(origin, TREASURY_KEY)
    )
    assert built.merchant_sompi == 40_000_000
    for pay_to, fee_to in [
        (on(target, MERCHANT_KEY), on(origin, TREASURY_KEY)),
        (on(origin, MERCHANT_KEY), on(target, TREASURY_KEY)),
    ]:
        with pytest.raises(
            sdk.TransactionBuildError, match="not on the payer's network"
        ):
            build_payment_transaction(**base, pay_to=pay_to, fee_to=fee_to)
    with pytest.raises(sdk.TransactionBuildError, match="unsupported network"):
        build_payment_transaction(
            **{**base, "network": "kaspa:testnet-11"},
            pay_to=on(origin, MERCHANT_KEY),
            fee_to=on(origin, TREASURY_KEY),
        )


@pytest.mark.parametrize("network", [TN10, MAINNET])
def test_client_wallet_address_follows_its_network(network: str) -> None:
    client = sdk.KasGateClient(
        PAYER_KEY, network=network, utxo_provider=lambda address: []
    )
    assert client.address == on(network, PAYER_KEY)
