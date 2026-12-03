"""kasgate-channels-v1 protocol pieces: compile determinism, voucher digests/headers, fees, models, params checks."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import kaspa
import pytest
from app.bip340 import verify_schnorr
from app.channels import (
    SOURCE_SHA256 as GW_SOURCE_SHA256,
)
from app.channels import (
    channel_address as gw_channel_address,
)
from app.channels import (
    closable as gw_closable,
)
from app.channels import (
    close_fee as gw_close_fee,
)
from app.channels import (
    decode_voucher_header as gw_decode,
)
from app.channels import (
    expected_script_public_key as gw_spk,
)
from app.channels.voucher import ChannelNetwork
from app.channels.voucher import voucher_digest as gw_digest
from channels_support import (
    BUYER_KEY,
    BUYER_PUB,
    OTHER_PUB,
    gateway_params,
)
from pydantic import ValidationError

import kasgate_client.channel_protocol as cp
from kasgate_client import (
    ChannelNetworkError,
    ChannelParams,
    ChannelProtocolError,
    Voucher,
    closable,
    close_fee,
    decode_voucher_header,
    encode_voucher_header,
    voucher_digest,
)

COV = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
# Public vectors from research/channels/vectors.json (kasgate-channels-v1 research, no keys).
DIGEST_VECTORS = [
    (
        2,
        0,
        60_000_000,
        "ddee27fb7bc99ea1da59df6f8134eff247f83a9d5f01841b8ab77a9402257270",
    ),
    (
        2,
        7,
        1_000_000_000,
        "8756c56c527bd0191469db8e8d7268dfcc3a23f5ee14c2f5bf6bc8e52d34d7d5",
    ),
    (
        1,
        1_099_511_627_776,
        4_611_686_018_427_387_904,
        "19096ffd8174ddbfd6484628cfd27700289b4781232431d366a4922a03ebc9f6",
    ),
]
SIGNED_VECTOR = {
    "sequence": 3,
    "settled_sompi": 75_000_000,
    "digest": "6af43f4201bb8300b38762e463b264247dbf3a87f56d6d9ad63bc309e67fd15c",
    "buyer_pubkey": "cef4f41c3cee43eed8e2a08b97fc65908f368126e737e67ea825b72405104fea",
    "signature": "2b7dbd0bc5d8de67a9fa66bc79f12d70d905bf84f8e52ed2b686a232644fd08abefbcc18c653dbefbbb393b973b1a153"
    "dec77868dec2d80062176caec12b432e",
}
# Pinned compile output for (BUYER_KEY, MERCHANT_KEY, TREASURY, 864000, 2_000_000): any compiler or source drift fails.
PINNED_SPK = (
    "0000aa20802fd6a7f6c2fc4862e64ba1938889e2bdc305af0c9e8ef0ca6f20fffa1b7d3987"
)
PINNED_REDEEM_SHA256 = (
    "5100a467381e69ac8a2fb30a63fa5bf1bfdee873bbed1a0e8ea7c835cb575845"
)


def params() -> ChannelParams:
    return ChannelParams.model_validate(gateway_params().model_dump(mode="json"))


# ------------------------------------------------------------------------------------------- compile


def test_bundled_source_is_the_pinned_gateway_source() -> None:
    raw = cp.SOURCE_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == cp.SOURCE_SHA256 == GW_SOURCE_SHA256
    gateway_source = (
        Path(__file__).resolve().parents[3] / "apps/gateway/app/channels/channel.sil"
    )
    assert raw == gateway_source.read_bytes()
    assert cp.load_source() == raw.decode()


def test_compile_is_deterministic_and_matches_the_gateway_exactly() -> None:
    p = params()
    first = cp.expected_script_public_key(p, BUYER_PUB)
    assert first == cp.expected_script_public_key(p, BUYER_PUB)
    assert first == gw_spk(gateway_params(), bytes.fromhex(BUYER_PUB))
    assert cp.channel_address(p, BUYER_PUB) == gw_channel_address(
        gateway_params(), bytes.fromhex(BUYER_PUB)
    )
    assert cp.channel_address(p, BUYER_PUB).startswith("kaspatest:p")
    assert first != cp.expected_script_public_key(
        p, OTHER_PUB
    )  # bound to the buyer key
    other_merchant = ChannelParams.model_validate(
        {**p.model_dump(), "merchant_pubkey": OTHER_PUB}
    )
    assert first != cp.expected_script_public_key(other_merchant, BUYER_PUB)
    assert first.hex() == PINNED_SPK
    assert (
        hashlib.sha256(cp.redeem_script(p, BUYER_PUB)).hexdigest()
        == PINNED_REDEEM_SHA256
    )
    assert (
        first[:2] == b"\x00\x00" and first[2] == 0xAA
    )  # P2SH (blake2b) script public key


def test_compiled_dispatch_tags_are_the_pinned_close_and_refund_tags() -> None:
    compiled = cp.compile_channel(params(), BUYER_PUB)
    tags = {str(e.name): bytes(e.dispatch_tag) for e in compiled.abi}
    assert tags == {"close": cp.CLOSE_DISPATCH_TAG, "refund": cp.REFUND_DISPATCH_TAG}


# ------------------------------------------------------------------------------------------- vouchers


@pytest.mark.parametrize(("network", "sequence", "settled", "digest"), DIGEST_VECTORS)
def test_voucher_digest_matches_the_contract_vectors(
    network: int, sequence: int, settled: int, digest: str
) -> None:
    assert (
        voucher_digest(bytes.fromhex(COV), sequence, settled, network).hex() == digest
    )
    assert (
        gw_digest(ChannelNetwork(network), bytes.fromhex(COV), sequence, settled).hex()
        == digest
    )


def test_voucher_message_layout() -> None:
    message = cp.voucher_message(2, bytes.fromhex(COV), 7, 1_000_000_000)
    assert message.hex() == ("02" + COV + "0700000000000000" + "00ca9a3b00000000")
    tag = hashlib.sha256(b"KasGate-Channel-Voucher-v1").digest()
    assert hashlib.sha256(tag + tag + message).digest() == voucher_digest(
        bytes.fromhex(COV), 7, 1_000_000_000
    )


def test_signed_vector_verifies_with_the_sdk_and_gateway_verifiers() -> None:
    digest = voucher_digest(
        bytes.fromhex(COV), SIGNED_VECTOR["sequence"], SIGNED_VECTOR["settled_sompi"]
    )  # type: ignore[arg-type]
    assert digest.hex() == SIGNED_VECTOR["digest"]
    assert verify_schnorr(
        digest,
        bytes.fromhex(SIGNED_VECTOR["buyer_pubkey"]),
        bytes.fromhex(SIGNED_VECTOR["signature"]),
    )  # type: ignore[arg-type]


def test_sdk_signatures_verify_against_the_gateway_verifier() -> None:
    key = kaspa.PrivateKey(BUYER_KEY)
    digest = voucher_digest(bytes.fromhex(COV), 1, 60_000_000)
    sigs = {cp.sign_digest_bip340(digest, key) for _ in range(3)}
    assert len(sigs) == 3  # BIP-340 aux randomness
    for sig in sigs:
        assert len(sig) == 64
        assert verify_schnorr(digest, bytes.fromhex(BUYER_PUB), sig)
        assert not verify_schnorr(
            voucher_digest(bytes.fromhex(COV), 2, 60_000_000),
            bytes.fromhex(BUYER_PUB),
            sig,
        )


def make_voucher(sequence: int = 1, settled: int = 60_000_000) -> Voucher:
    key = kaspa.PrivateKey(BUYER_KEY)
    sig = cp.sign_digest_bip340(
        voucher_digest(bytes.fromhex(COV), sequence, settled), key
    )
    return Voucher(
        covenant_id=COV, sequence=sequence, settled_sompi=settled, sig=sig.hex()
    )


def test_header_is_unpadded_base64url_of_the_jcs_json() -> None:
    voucher = make_voucher()
    header = encode_voucher_header(voucher)
    assert "=" not in header and "+" not in header and "/" not in header
    raw = base64.urlsafe_b64decode(header + "=" * (-len(header) % 4))
    payload = {
        "covenant_id": COV,
        "sequence": 1,
        "settled_sompi": 60_000_000,
        "sig": voucher.sig,
    }
    assert (
        raw == json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    )  # RFC 8785 for this shape
    assert raw.startswith(b'{"covenant_id":"') and raw.index(b'"sequence"') < raw.index(
        b'"settled_sompi"'
    ) < raw.index(b'"sig"')
    assert decode_voucher_header(header) == voucher
    parsed = gw_decode(header)  # the gateway's own decoder accepts it
    assert (parsed.covenant_id, parsed.sequence, parsed.settled_sompi, parsed.sig) == (
        COV,
        1,
        60_000_000,
        voucher.sig,
    )
    assert len(header) <= 1024


def test_header_decoder_rejects_non_canonical_forms() -> None:
    header = encode_voucher_header(make_voucher())
    for bad in (
        header + "=",
        "",
        "!!!",
        base64.urlsafe_b64encode(b"{}").decode().rstrip("="),
    ):
        with pytest.raises(ChannelProtocolError):
            decode_voucher_header(bad)
    spaced = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "covenant_id": COV,
                    "sequence": 1,
                    "settled_sompi": 1,
                    "sig": "00" * 64,
                },
                sort_keys=True,
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    with pytest.raises(ChannelProtocolError):
        decode_voucher_header(spaced)


def test_voucher_model_forbids_extra_fields_and_bad_values() -> None:
    with pytest.raises(ValidationError):
        Voucher.model_validate({**make_voucher().model_dump(), "extra": 1})
    with pytest.raises(ValidationError):
        make_voucher(sequence=0)
    with pytest.raises(ValidationError):
        Voucher(covenant_id=COV, sequence=1, settled_sompi=1, sig="zz" * 64)


@pytest.mark.parametrize(
    "settled",
    [
        0,
        1,
        20_000_000,
        39_999_999,
        40_000_000,
        40_000_001,
        1_333_333_334,
        10**12,
        2**62,
    ],
)
def test_fee_and_closable_match_the_gateway(settled: int) -> None:
    assert close_fee(settled) == gw_close_fee(settled)
    assert closable(settled) == gw_closable(settled)


def test_close_threshold_is_exactly_0_4_kas() -> None:
    assert not closable(39_999_999)
    assert closable(40_000_000)
    assert close_fee(40_000_000) == 20_000_000
    assert close_fee(2_000_000_000) == 30_000_000  # 1.5 %


# ------------------------------------------------------------------------------------------- models and params


def test_response_models_ignore_unknown_fields_but_require_the_typed_ones() -> None:
    body = gateway_params().model_dump(mode="json")
    parsed = ChannelParams.model_validate({**body, "future": [1, 2]})
    assert parsed.price_sompi == 60_000_000
    for name in body:
        with pytest.raises(ValidationError):
            ChannelParams.model_validate({k: v for k, v in body.items() if k != name})
    with pytest.raises(ValidationError):
        ChannelParams.model_validate(
            {**body, "price_sompi": "60000000"}
        )  # typed: strict ints
    with pytest.raises(ValidationError):
        ChannelParams.model_validate({**body, "network": "mainnet"})


def test_request_model_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        cp.ChannelOpenRequest.model_validate(
            {
                "slug": "s",
                "funding_txid": "a" * 64,
                "output_index": 0,
                "buyer_pubkey": "b" * 64,
                "capacity_sompi": 1,
                "x": 1,
            }
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"source_sha256": "0" * 64},
        {"compiler_version": "kaspa==2.2.0"},
        {"voucher_tag": "Other-Tag"},
        {"timeout_daa": 100},
        {"max_miner_fee_sompi": 1},
        {
            "treasury_address": "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
        },
    ],
)
def test_params_that_differ_from_the_pinned_contract_are_refused(
    patch: dict[str, object],
) -> None:
    bad = ChannelParams.model_validate({**params().model_dump(), **patch})
    with pytest.raises(ChannelProtocolError):
        cp.verify_params(bad)
    with pytest.raises(ChannelProtocolError):
        cp.compile_channel(bad, BUYER_PUB)


def test_resolve_network_guard() -> None:
    assert (
        cp.resolve_network("testnet-10")
        == cp.resolve_network("kaspa:testnet-10")
        == "testnet-10"
    )
    for name in ("mainnet", "kaspa:mainnet"):
        with pytest.raises(ChannelNetworkError, match="refused"):
            cp.resolve_network(name)
        with pytest.raises(ChannelNetworkError, match="no mainnet contract"):
            cp.resolve_network(name, allow_mainnet=True)
    with pytest.raises(ChannelNetworkError):
        cp.resolve_network("testnet-11")


def test_private_key_errors_never_echo_the_key() -> None:
    secret = "zz" + "ab" * 31
    with pytest.raises(ChannelProtocolError) as info:
        cp.parse_private_key_hex(secret)
    assert secret not in str(info.value)
