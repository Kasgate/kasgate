"""Gateway voucher verifier: offline tests with throwaway keys (no node, no funds)."""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels import (
    FEE_FLOOR_SOMPI,
    MAX_SCRIPT_INT,
    ChannelNetwork,
    ChannelParams,
    ChannelState,
    Voucher,
    VoucherError,
    VoucherVerifier,
    close_fee,
    voucher_digest,
    voucher_message,
)

VECTORS = json.loads(Path(__file__).parents[1].joinpath("vectors.json").read_text(encoding="utf-8"))
COVENANT = bytes(range(32))
PRICE = 60_000_000
CAPACITY = 10_000_000_000


class Buyer:
    def __init__(self) -> None:
        self.secret = os.urandom(32)
        self.pubkey = public_key_from_secret(self.secret)

    def voucher(
        self,
        sequence: int,
        settled: int,
        *,
        network: ChannelNetwork = ChannelNetwork.TESTNET_10,
        covenant: bytes = COVENANT,
    ) -> Voucher:
        digest = voucher_digest(network, covenant, sequence, settled)
        signature = sign_schnorr(digest, self.secret, os.urandom(32))
        return Voucher(sequence=sequence, settled_sompi=settled, signature=signature)


@pytest.fixture
def buyer() -> Buyer:
    return Buyer()


@pytest.fixture
def channel(buyer: Buyer) -> ChannelParams:
    return ChannelParams(
        network=ChannelNetwork.TESTNET_10,
        covenant_id=COVENANT,
        buyer_pubkey=buyer.pubkey,
        capacity_sompi=CAPACITY,
        price_sompi=PRICE,
    )


def code_of(channel: ChannelParams, state: ChannelState, voucher: Voucher) -> str:
    with pytest.raises(VoucherError) as info:
        VoucherVerifier().verify(channel, state, voucher)
    return info.value.code


def test_digest_vectors_match_cross_test_file() -> None:
    assert VECTORS["tag"] == "KasGate-Channel-Voucher-v1"
    for vector in VECTORS["vectors"]:
        network = ChannelNetwork(vector["network"])
        cov = bytes.fromhex(vector["covenant_id"])
        message = voucher_message(network, cov, vector["sequence"], vector["settled_sompi"])
        assert message.hex() == vector["message"]
        assert voucher_digest(network, cov, vector["sequence"], vector["settled_sompi"]).hex() == vector["digest"]
        tag_hash = hashlib.sha256(b"KasGate-Channel-Voucher-v1").digest()
        assert hashlib.sha256(tag_hash + tag_hash + message).hexdigest() == vector["digest"]
    for settled, fee in VECTORS["fees"]:
        assert close_fee(settled) == fee


def test_signed_vector_verifies() -> None:
    signed = VECTORS["signed"]
    channel = ChannelParams(
        network=ChannelNetwork(signed["network"]),
        covenant_id=signed["covenant_id"],
        buyer_pubkey=signed["buyer_pubkey"],
        capacity_sompi=CAPACITY,
        price_sompi=1,
    )
    voucher = Voucher(sequence=signed["sequence"], settled_sompi=signed["settled_sompi"], signature=signed["signature"])
    new_state = VoucherVerifier().verify(channel, ChannelState(), voucher)
    assert new_state == ChannelState(highest_sequence=3, settled_sompi=75_000_000)


def test_happy_path_sequence(channel: ChannelParams, buyer: Buyer) -> None:
    verifier = VoucherVerifier()
    state = ChannelState()
    for sequence in range(3):
        state = verifier.verify(channel, state, buyer.voucher(sequence, PRICE * (sequence + 1)))
    assert state == ChannelState(highest_sequence=2, settled_sompi=3 * PRICE)


def test_async_verify(channel: ChannelParams, buyer: Buyer) -> None:
    state = asyncio.run(VoucherVerifier().verify_async(channel, ChannelState(), buyer.voucher(0, PRICE)))
    assert state.settled_sompi == PRICE


def test_replay_and_old_sequence_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    state = ChannelState(highest_sequence=4, settled_sompi=PRICE)
    assert code_of(channel, state, buyer.voucher(4, 2 * PRICE)) == "stale_sequence"
    assert code_of(channel, state, buyer.voucher(3, 3 * PRICE)) == "stale_sequence"
    replay = buyer.voucher(5, 2 * PRICE)
    state = VoucherVerifier().verify(channel, state, replay)
    assert code_of(channel, state, replay) == "stale_sequence"


def test_settled_must_not_decrease_and_must_cover_price(channel: ChannelParams, buyer: Buyer) -> None:
    state = ChannelState(highest_sequence=1, settled_sompi=3 * PRICE)
    assert code_of(channel, state, buyer.voucher(2, 2 * PRICE)) == "settled_decreased"
    assert code_of(channel, state, buyer.voucher(2, 3 * PRICE)) == "underpaid_call"
    assert code_of(channel, state, buyer.voucher(2, 4 * PRICE - 1)) == "underpaid_call"
    VoucherVerifier().verify(channel, state, buyer.voucher(2, 4 * PRICE))


def test_over_capacity_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    state = ChannelState(highest_sequence=1, settled_sompi=CAPACITY - PRICE + 1)
    assert code_of(channel, state, buyer.voucher(2, CAPACITY + 1)) == "over_capacity"
    VoucherVerifier().verify(
        channel, ChannelState(highest_sequence=1, settled_sompi=CAPACITY - PRICE), buyer.voucher(2, CAPACITY)
    )


def test_cross_network_and_cross_covenant_replay_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    assert code_of(channel, ChannelState(), buyer.voucher(0, PRICE, network=ChannelNetwork.MAINNET)) == "bad_signature"
    assert code_of(channel, ChannelState(), buyer.voucher(0, PRICE, covenant=bytes(32))) == "bad_signature"


def test_wrong_tag_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    tag_hash = hashlib.sha256(b"Some-Other-Tag-v1").digest()
    message = voucher_message(channel.network, COVENANT, 0, PRICE)
    digest = hashlib.sha256(tag_hash + tag_hash + message).digest()
    voucher = Voucher(sequence=0, settled_sompi=PRICE, signature=sign_schnorr(digest, buyer.secret, os.urandom(32)))
    assert code_of(channel, ChannelState(), voucher) == "bad_signature"
    plain = hashlib.sha256(message).digest()  # untagged hash is also rejected
    voucher = Voucher(sequence=0, settled_sompi=PRICE, signature=sign_schnorr(plain, buyer.secret, os.urandom(32)))
    assert code_of(channel, ChannelState(), voucher) == "bad_signature"


def test_wrong_key_and_tampered_amount_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    other = Buyer().voucher(0, PRICE)
    assert code_of(channel, ChannelState(), other) == "bad_signature"
    good = buyer.voucher(0, PRICE)
    tampered = Voucher(sequence=0, settled_sompi=PRICE + 1, signature=good.signature)
    assert code_of(channel, ChannelState(), tampered) == "bad_signature"


def test_overflow_and_type_strictness(buyer: Buyer) -> None:
    with pytest.raises(VoucherError):
        voucher_digest(ChannelNetwork.TESTNET_10, COVENANT, 2**63, 1)
    with pytest.raises(VoucherError):
        voucher_digest(ChannelNetwork.TESTNET_10, COVENANT, 1, -1)
    with pytest.raises(VoucherError):
        close_fee(MAX_SCRIPT_INT + 1)
    with pytest.raises(ValidationError):
        Voucher(sequence=2**63, settled_sompi=1, signature=bytes(64))
    with pytest.raises(ValidationError):
        Voucher(sequence="1", settled_sompi=1, signature=bytes(64))
    with pytest.raises(ValidationError):
        Voucher(sequence=1, settled_sompi=1, signature=bytes(63))
    with pytest.raises(ValidationError):
        Voucher(sequence=1, settled_sompi=1, signature=bytes(64), extra=1)
    with pytest.raises(VoucherError):
        voucher_message(ChannelNetwork.TESTNET_10, bytes(31), 1, 1)
    assert MAX_SCRIPT_INT == 2**63 - 1


def test_fee_floor_and_ceil_edges() -> None:
    assert close_fee(0) == FEE_FLOOR_SOMPI
    assert close_fee(1_333_333_333) == 20_000_000  # 19_999_999.95 -> ceil = 20_000_000
    assert close_fee(1_333_333_334) == 20_000_001  # 20_000_000.01 -> ceil
    assert close_fee(1_333_333_335) == 20_000_001
    assert close_fee(2_000_000_000) == 30_000_000  # exact multiple, no rounding up
    assert close_fee(2_000_000_001) == 30_000_001  # 30_000_000.015 -> ceil


def test_close_infeasible_rejected(channel: ChannelParams, buyer: Buyer) -> None:
    cheap = channel.model_copy(update={"price_sompi": 1})
    assert code_of(cheap, ChannelState(), buyer.voucher(0, 39_999_999)) == "close_infeasible"
    VoucherVerifier().verify(cheap, ChannelState(), buyer.voucher(0, 40_000_000))


def test_hex_input_accepted() -> None:
    voucher = Voucher.model_validate({"sequence": 1, "settled_sompi": 1, "signature": "00" * 64})
    assert voucher.signature == bytes(64)
    with pytest.raises(ValidationError):
        Voucher.model_validate({"sequence": 1, "settled_sompi": 1, "signature": "zz"})
