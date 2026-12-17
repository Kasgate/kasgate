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
        614_891_469_123_651_653,  # MAX_FEE_BASE_SOMPI, the largest settled the covenant accepts
        "ffdd974ea11bb6a4e0f788bd8d744e9becd3fd2657f77caadffbf0c5913cc50a",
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
    "0000aa200bb833a1cf8bcfbaf2cbdf1427591d3a6fbb8e0ef8150e4333a56f701d48be9187"
)
PINNED_REDEEM_SHA256 = (
    "951b482b785c0023dcb410095607ed70eef8b88dc863e2022737ccb90c4b8fba"
)
# The same constructor on the earlier 1.5 % covenant (channel_v1_150bps.sil): the pins from before the 1.0 % change.
LEGACY_PINNED_SPK = (
    "0000aa2091ebaa002a2dd119f6802c00e37ea93172d781c290e0031524b3d0aa4ef1e57187"
)
LEGACY_PINNED_REDEEM_SHA256 = (
    "55cdf6b084debffab1eb0728c41feaaab1b7211dab8a934b5f6dede79d1d1119"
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
        cp.MAX_FEE_BASE_SOMPI,
    ],
)
def test_fee_and_closable_match_the_gateway(settled: int) -> None:
    assert close_fee(settled) == gw_close_fee(settled)
    assert closable(settled) == gw_closable(settled)


def test_close_threshold_is_exactly_0_4_kas() -> None:
    assert not closable(39_999_999)
    assert closable(40_000_000)
    assert close_fee(40_000_000) == 20_000_000
    assert close_fee(2_000_000_000) == 20_000_000  # 1.0 % == the 0.2 KAS floor
    assert close_fee(3_000_000_000) == 30_000_000  # 1.0 %
    assert close_fee(2_000_000_001) == 20_000_001  # 1.0 %, rounded up
    # a channel opened on the earlier 1.5 % covenant keeps its rate and the same floor / threshold
    assert not closable(39_999_999, cp.LEGACY_CLOSE_FEE_BPS)
    assert closable(40_000_000, cp.LEGACY_CLOSE_FEE_BPS)
    assert close_fee(2_000_000_000, cp.LEGACY_CLOSE_FEE_BPS) == 30_000_000  # 1.5 %
    with pytest.raises(ChannelProtocolError):
        close_fee(2_000_000_000, 125)


def test_close_fee_matches_the_gateway_at_both_covenant_rates() -> None:
    for settled in (0, 1, 40_000_000, 1_333_333_333, 2_000_000_001, 10**12, MAX_FEE_BASE):
        for bps in (cp.CLOSE_FEE_BPS, cp.LEGACY_CLOSE_FEE_BPS):
            assert close_fee(settled, bps) == gw_close_fee(settled, bps)
            assert cp.fits_capacity(settled, 10**15, bps) == (
                settled + gw_close_fee(settled, bps) + 22_000_000 <= 10**15
            )


def test_legacy_150bps_channel_compiles_to_its_original_script() -> None:
    legacy = ChannelParams.model_validate(
        {**params().model_dump(), "source_sha256": cp.LEGACY_SOURCE_SHA256}
    )
    cp.verify_params(legacy)
    assert cp.close_fee_bps_of(legacy) == 150
    assert cp.close_fee_bps_of(params()) == 100
    assert cp.expected_script_public_key(legacy, BUYER_PUB).hex() == LEGACY_PINNED_SPK
    assert (
        hashlib.sha256(cp.redeem_script(legacy, BUYER_PUB)).hexdigest()
        == LEGACY_PINNED_REDEEM_SHA256
    )
    assert hashlib.sha256(cp.LEGACY_SOURCE_PATH.read_bytes()).hexdigest() == cp.LEGACY_SOURCE_SHA256
    gateway_legacy = (
        Path(__file__).resolve().parents[3] / "apps/gateway/app/channels/channel_v1_150bps.sil"
    )
    assert cp.LEGACY_SOURCE_PATH.read_bytes() == gateway_legacy.read_bytes()
    unknown = ChannelParams.model_validate({**params().model_dump(), "source_sha256": "ab" * 32})
    with pytest.raises(ChannelProtocolError):
        cp.verify_params(unknown)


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
        ChannelParams.model_validate({**body, "network": "testnet-11"})
    # mainnet params parse (Wave 4A) but never verify or compile without the explicit opt-in
    mainnet = ChannelParams.model_validate({**body, "network": "mainnet"})
    with pytest.raises(ChannelNetworkError, match="opt-in"):
        cp.verify_params(mainnet)
    with pytest.raises(ChannelNetworkError, match="opt-in"):
        cp.compile_channel(mainnet, BUYER_PUB)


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
        with pytest.raises(ChannelNetworkError, match="refused.*opt-in"):
            cp.resolve_network(name)
        assert cp.resolve_network(name, allow_mainnet=True) == "mainnet"
    for bad in ("testnet-11", "kaspa:testnet-11", "MAINNET", ""):
        with pytest.raises(ChannelNetworkError):
            cp.resolve_network(bad, allow_mainnet=True)
    assert cp.network_byte("testnet-10") == 0x02
    assert cp.network_byte("mainnet") == 0x01
    with pytest.raises(ChannelNetworkError):
        cp.network_byte("kaspa:mainnet")  # canonical names only


def test_private_key_errors_never_echo_the_key() -> None:
    secret = "zz" + "ab" * 31
    with pytest.raises(ChannelProtocolError) as info:
        cp.parse_private_key_hex(secret)
    assert secret not in str(info.value)


# ------------------------------------------------------------------------------------ wave 3 hardening (channel.sil)

MAX_FEE_BASE = (
    614_891_469_123_651_653  # == channel.sil MAX_FEE_BASE == (2**63 - 1 - 999) // 15
)
ZERO_COV = "00" * 32


def test_max_fee_base_constant_and_pinned_source_hash() -> None:
    assert cp.MAX_FEE_BASE_SOMPI == MAX_FEE_BASE == (cp.MAX_SCRIPT_INT - 999) // 15
    assert cp.MAX_FEE_BASE_SOMPI * 15 + 999 <= cp.MAX_SCRIPT_INT
    assert (cp.MAX_FEE_BASE_SOMPI + 1) * 15 + 999 > cp.MAX_SCRIPT_INT
    assert f"int constant MAX_FEE_BASE = {MAX_FEE_BASE};" in cp.load_source()
    assert "require(tx.inputs.length == 1);" in cp.load_source()
    assert cp.SOURCE_SHA256 == hashlib.sha256(cp.SOURCE_PATH.read_bytes()).hexdigest()
    assert cp.CLOSE_DISPATCH_TAG.hex() == "ecabfcc8"
    assert cp.REFUND_DISPATCH_TAG.hex() == "17a2027b"


def test_fee_and_capacity_helpers_stop_at_max_fee_base() -> None:
    assert (
        close_fee(MAX_FEE_BASE)
        == gw_close_fee(MAX_FEE_BASE)
        == (MAX_FEE_BASE * 10 + 999) // 1000
    )
    assert close_fee(MAX_FEE_BASE, cp.LEGACY_CLOSE_FEE_BPS) == (MAX_FEE_BASE * 15 + 999) // 1000
    for bad in (MAX_FEE_BASE + 1, cp.MAX_SCRIPT_INT, -1):
        with pytest.raises(ChannelProtocolError):
            close_fee(bad)
    assert cp.fits_capacity(1_000_000, 10**12)
    # the covenant would reject a settled above MAX_FEE_BASE, so it never "fits" any capacity (no exception either)
    assert cp.fits_capacity(MAX_FEE_BASE + 1, cp.MAX_SCRIPT_INT) is False
    assert cp.fits_capacity(cp.MAX_SCRIPT_INT, cp.MAX_SCRIPT_INT) is False


def test_voucher_digest_rejects_zero_covenant_id_and_oversized_settled() -> None:
    assert voucher_digest(bytes.fromhex(COV), 1, MAX_FEE_BASE)  # the boundary signs
    with pytest.raises(ChannelProtocolError, match="all zero"):
        voucher_digest(bytes(32), 1, 1_000_000)
    with pytest.raises(ChannelProtocolError, match="all zero"):
        cp.voucher_message(2, bytes(32), 1, 1_000_000)
    with pytest.raises(ChannelProtocolError, match="MAX_FEE_BASE_SOMPI"):
        voucher_digest(bytes.fromhex(COV), 1, MAX_FEE_BASE + 1)
    with pytest.raises(ChannelProtocolError, match="sequence"):
        voucher_digest(bytes.fromhex(COV), cp.MAX_SCRIPT_INT + 1, 1)
    with pytest.raises(ChannelProtocolError, match="32 bytes"):
        voucher_digest(bytes(31), 1, 1)


def test_voucher_model_rejects_zero_covenant_id_and_settled_above_max_fee_base() -> (
    None
):
    ok = Voucher(covenant_id=COV, sequence=1, settled_sompi=MAX_FEE_BASE, sig="00" * 64)
    assert ok.settled_sompi == MAX_FEE_BASE
    with pytest.raises(ValidationError):
        Voucher(
            covenant_id=COV, sequence=1, settled_sompi=MAX_FEE_BASE + 1, sig="00" * 64
        )
    with pytest.raises(ValidationError):
        Voucher(covenant_id=ZERO_COV, sequence=1, settled_sompi=1, sig="00" * 64)
    with pytest.raises(
        ValidationError
    ):  # the pending-voucher record of the local state follows the same bound
        from kasgate_client.channel_state import PendingVoucher

        PendingVoucher(sequence=1, settled_sompi=MAX_FEE_BASE + 1, sig="00" * 64)
    # a header carrying either is refused by the decoder (merchant side) as malformed
    for payload in (
        {"covenant_id": ZERO_COV, "sequence": 1, "settled_sompi": 1, "sig": "00" * 64},
        {
            "covenant_id": COV,
            "sequence": 1,
            "settled_sompi": MAX_FEE_BASE + 1,
            "sig": "00" * 64,
        },
    ):
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        with pytest.raises(ChannelProtocolError):
            decode_voucher_header(base64.urlsafe_b64encode(raw).decode().rstrip("="))
