"""Tests for app.pay_addresses (KasGate Pay, KCOS-19, testnet-10): address validation and L1 settlement proof."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from typing import Any

import pytest
from kaspa import Address, PrivateKey, address_from_script_public_key, pay_to_address_script, pay_to_script_hash_script

from app.config import Settings
from app.pay_addresses import (
    MAX_INPUT_CHARS,
    MAX_SOMPI,
    SUPPORTED_RAILS,
    L1SettlementVerification,
    SettlementAddressError,
    ValidatedSettlementTarget,
    eip55_checksum,
    keccak256,
    validate_settlement_address,
    verify_pay_l1_settlement,
)
from app.payments import PaymentVerificationError, RpcUnavailableError

# ---------------------------------------------------------------------------------------------- reference encoders

_KASPA_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GENERATORS = (0x98F2BC8E61, 0x79B76D99E2, 0xF33E5FB3C4, 0xAE2EABE2A8, 0x1E4F43E470)
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _polymod(values: list[int]) -> int:
    c = 1
    for d in values:
        c0 = c >> 35
        c = ((c & 0x07FFFFFFFF) << 5) ^ d
        for i in range(5):
            if (c0 >> i) & 1:
                c ^= _GENERATORS[i]
    return c ^ 1


def _kaspa_from_values(prefix: str, values: list[int]) -> str:
    """Bech32-encode raw 5-bit values with the Kaspa checksum (lets tests craft malformed payloads)."""
    pre = [ord(ch) & 0x1F for ch in prefix] + [0]
    checksum = _polymod(pre + values + [0] * 8)
    tail = [(checksum >> (5 * (7 - i))) & 0x1F for i in range(8)]
    return prefix + ":" + "".join(_KASPA_CHARSET[v] for v in values + tail)


def _kaspa(version: int, key: bytes, prefix: str = "kaspatest") -> str:
    data = bytes([version]) + key
    number = int.from_bytes(data, "big")
    total_bits = len(data) * 8
    pad = (-total_bits) % 5
    number <<= pad
    count = (total_bits + pad) // 5
    values = [(number >> (5 * (count - 1 - i))) & 0x1F for i in range(count)]
    return _kaspa_from_values(prefix, values)


def _b58encode(raw: bytes) -> str:
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _BASE58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


def _b58check(payload: bytes) -> str:
    return _b58encode(payload + hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4])


def _flip_case_of_first_letter(value: str) -> str:
    for index, char in enumerate(value):
        if char.isalpha():
            return value[:index] + char.swapcase() + value[index + 1 :]
    raise AssertionError("no letter to flip")


def _error_code(asset: str, chain: str, address: str, network: str = "kaspa:testnet-10") -> str:
    with pytest.raises(SettlementAddressError) as info:
        validate_settlement_address(asset, chain, address, network=network)
    return info.value.code


# ---------------------------------------------------------------------------------------------- vectors

TN10 = "kaspa:testnet-10"
KEY = PrivateKey("02" * 32)
SCHNORR_TN = KEY.to_address("testnet").to_string()
SCHNORR_MAIN = KEY.to_address("mainnet").to_string()
P2SH_TN = address_from_script_public_key(pay_to_script_hash_script(b"\x51"), "testnet").to_string()  # type: ignore[arg-type]
ECDSA_TN = _kaspa(1, bytes([2]) + bytes(range(1, 33)))
OTHER_TN = PrivateKey("03" * 32).to_address("testnet").to_string()

EIP55_VECTORS = [
    "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
    "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
    "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB",
    "0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb",
]
SOLANA_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNyFWwXT6DqSTTHYBu"
SOLANA_WSOL = "So11111111111111111111111111111111111111112"
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRON_ZERO = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
TRON_BURN = "T9yD14Nj9j7xAB4dbGeiX9h8upfCg3PBbY"  # 0x41 + 18 zero bytes + 0xdead

RAIL_ADDRESSES: dict[tuple[str, str], str] = {
    ("KAS", "kaspa"): SCHNORR_TN,
    ("KUSDT", "kaspa"): SCHNORR_TN,
    ("USDC", "base"): EIP55_VECTORS[0],
    ("USDC", "solana"): SOLANA_USDC_MINT,
    ("USDT", "bnb"): EIP55_VECTORS[1],
    ("USDT", "trc20"): TRON_USDT_CONTRACT,
    ("USDT", "base"): EIP55_VECTORS[2],
    ("USDT", "solana"): SOLANA_USDT_MINT,
}


# ---------------------------------------------------------------------------------------------- primitives


def test_keccak256_is_original_keccak_not_nist_sha3() -> None:
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    assert keccak256(b"").hex() != hashlib.sha3_256(b"").hexdigest()
    # multi-block input (> 136 bytes rate) and exact-rate boundary
    assert len(keccak256(b"a" * 300)) == 32
    assert keccak256(b"a" * 135) != keccak256(b"a" * 136) != keccak256(b"a" * 137)


@pytest.mark.parametrize("vector", EIP55_VECTORS)
def test_eip55_checksum_matches_official_vectors(vector: str) -> None:
    assert "0x" + eip55_checksum(vector[2:]) == vector
    assert "0x" + eip55_checksum(vector[2:].upper()) == vector


def test_reference_kaspa_encoder_agrees_with_the_sdk() -> None:
    assert _kaspa(0, bytes.fromhex(str(pay_to_address_script(Address(SCHNORR_TN)).script)[2:-2])) == SCHNORR_TN
    assert Address.validate(ECDSA_TN)
    assert str(Address(ECDSA_TN).version) == "PubKeyECDSA"
    assert str(Address(P2SH_TN).version) == "ScriptHash"
    assert str(Address(SCHNORR_TN).version) == "PubKey"


# ---------------------------------------------------------------------------------------------- rails


def test_supported_rails_are_exactly_the_eight_pairs() -> None:
    assert frozenset(RAIL_ADDRESSES) == SUPPORTED_RAILS
    assert len(SUPPORTED_RAILS) == 8


@pytest.mark.parametrize(("rail", "address"), sorted(RAIL_ADDRESSES.items()))
def test_every_supported_rail_validates(rail: tuple[str, str], address: str) -> None:
    target = validate_settlement_address(rail[0], rail[1], address)
    assert isinstance(target, ValidatedSettlementTarget)
    assert (target.asset, target.chain, target.address, target.network) == (rail[0], rail[1], address, TN10)


def test_validated_target_is_frozen_and_strict() -> None:
    target = validate_settlement_address("KAS", "kaspa", SCHNORR_TN)
    with pytest.raises(ValueError):  # noqa: PT011
        target.address = "x"  # type: ignore[misc]
    with pytest.raises(ValueError):  # noqa: PT011
        ValidatedSettlementTarget.model_validate({**target.model_dump(), "extra": 1})


@pytest.mark.parametrize(
    ("asset", "chain"),
    [("KAS", "base"), ("KAS", "solana"), ("USDC", "trc20"), ("USDC", "bnb"), ("USDC", "kaspa"), ("USDT", "kaspa")],
)
def test_unsupported_rail_pairs_are_rejected(asset: str, chain: str) -> None:
    assert _error_code(asset, chain, SCHNORR_TN) == "unsupported_rail"


@pytest.mark.parametrize(
    ("asset", "chain", "code"),
    [
        ("DOGE", "kaspa", "unsupported_asset"),
        ("kas", "kaspa", "unsupported_asset"),
        ("Usdc", "base", "unsupported_asset"),
        ("KAS", "ethereum", "unsupported_chain"),
        ("KAS", "Kaspa", "unsupported_chain"),
        ("USDC", "BASE", "unsupported_chain"),
    ],
)
def test_unknown_asset_or_chain_and_wrong_casing_are_rejected(asset: str, chain: str, code: str) -> None:
    assert _error_code(asset, chain, SCHNORR_TN) == code


def test_settlement_address_error_carries_code_and_message() -> None:
    with pytest.raises(SettlementAddressError) as info:
        validate_settlement_address("KAS", "kaspa", "")
    assert isinstance(info.value, ValueError)
    assert info.value.code == "empty_input"
    assert info.value.message == str(info.value)


@pytest.mark.parametrize("network", ["kaspa:testnet-11", "kaspa:testnet-12", "mainnet", "ethereum"])
def test_unsupported_networks_are_rejected_for_every_rail(network: str) -> None:
    for (asset, chain), address in RAIL_ADDRESSES.items():
        assert _error_code(asset, chain, address, network) == "unsupported_network"


# ---------------------------------------------------------------------------------------------- Kaspa


@pytest.mark.parametrize(("label", "address"), [("schnorr", SCHNORR_TN), ("ecdsa", ECDSA_TN), ("p2sh", P2SH_TN)])
def test_kaspa_testnet_address_versions_are_accepted(label: str, address: str) -> None:
    assert address.startswith("kaspatest:"), label
    assert Address.validate(address)
    assert validate_settlement_address("KAS", "kaspa", address).address == address


# The v1 (ECDSA) mainnet address from the launch checklist, plus v0 (Schnorr) and v8 (P2SH) mainnet addresses.
ECDSA_MAIN = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr"
P2SH_MAIN = address_from_script_public_key(pay_to_script_hash_script(b"\x51"), "mainnet").to_string()  # type: ignore[arg-type]
MAINNET = "kaspa:mainnet"


@pytest.mark.parametrize(("label", "address"), [("schnorr", SCHNORR_MAIN), ("ecdsa", ECDSA_MAIN), ("p2sh", P2SH_MAIN)])
def test_kaspa_mainnet_address_versions_are_accepted_on_mainnet(label: str, address: str) -> None:
    assert address.startswith("kaspa:"), label
    assert Address.validate(address)
    target = validate_settlement_address("KAS", "kaspa", address, network=MAINNET)
    assert (target.address, target.network) == (address, MAINNET)


def test_kaspa_v1_ecdsa_mainnet_address_is_version_1() -> None:
    assert len(ECDSA_MAIN.split(":")[1]) == 63  # 33-byte compressed ECDSA key
    assert validate_settlement_address("KAS", "kaspa", ECDSA_MAIN, network=MAINNET).address == ECDSA_MAIN


@pytest.mark.parametrize("address", [SCHNORR_TN, ECDSA_TN, P2SH_TN])
def test_kaspa_testnet_address_is_rejected_on_mainnet(address: str) -> None:
    assert _error_code("KAS", "kaspa", address, MAINNET) == "testnet_address_rejected"


def test_kaspa_mainnet_validation_keeps_checksum_and_case_rules() -> None:
    assert _error_code("KAS", "kaspa", SCHNORR_MAIN[:-1] + ("q" if SCHNORR_MAIN[-1] != "q" else "p"), MAINNET) == (
        "invalid_checksum"
    )
    assert _error_code("KAS", "kaspa", SCHNORR_MAIN.upper(), MAINNET) in {"invalid_kaspa_prefix", "mixed_case_address"}
    assert _error_code("KAS", "kaspa", "kaspadev:" + SCHNORR_MAIN.split(":")[1], MAINNET) == "invalid_kaspa_prefix"


def test_non_kaspa_rails_validate_the_same_on_mainnet() -> None:
    for (asset, chain), address in RAIL_ADDRESSES.items():
        if chain == "kaspa":
            continue
        assert validate_settlement_address(asset, chain, address, network=MAINNET).network == MAINNET


def test_kaspa_mainnet_address_is_rejected_on_tn10() -> None:
    assert Address.validate(SCHNORR_MAIN)
    assert _error_code("KAS", "kaspa", SCHNORR_MAIN) == "mainnet_address_rejected"
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(range(1, 33)), prefix="kaspa")) == "mainnet_address_rejected"


def test_kaspa_other_prefixes_are_rejected() -> None:
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(range(1, 33)), prefix="kaspasim")) == "invalid_kaspa_prefix"
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(range(1, 33)), prefix="bitcoincash")) == "invalid_kaspa_prefix"


def test_kaspa_checksum_corruption_is_rejected() -> None:
    last = SCHNORR_TN[-1]
    swapped = "q" if last != "q" else "p"
    assert _error_code("KAS", "kaspa", SCHNORR_TN[:-1] + swapped) == "invalid_checksum"
    middle = SCHNORR_TN[:20] + ("q" if SCHNORR_TN[20] != "q" else "p") + SCHNORR_TN[21:]
    assert _error_code("KAS", "kaspa", middle) == "invalid_checksum"
    assert not Address.validate(middle)


def test_kaspa_mixed_and_upper_case_are_rejected() -> None:
    body = SCHNORR_TN.split(":")[1]
    assert _error_code("KAS", "kaspa", "kaspatest:" + body[:10] + body[10:].upper()) == "mixed_case_address"
    assert _error_code("KAS", "kaspa", "kaspatest:" + body.upper()) == "mixed_case_address"
    assert _error_code("KAS", "kaspa", "KASPATEST:" + body) == "invalid_kaspa_prefix"


@pytest.mark.parametrize(
    "address", ["kaspatest", "kaspatest:", "kaspatest:q", "kaspatest:qq:qq", ":qpzry9x8", "kaspatest::"]
)
def test_kaspa_structurally_malformed_addresses_are_rejected(address: str) -> None:
    assert _error_code("KAS", "kaspa", address) in {"invalid_kaspa_address", "invalid_kaspa_prefix"}


@pytest.mark.parametrize("char", ["b", "i", "o", "1"])
def test_kaspa_characters_outside_the_charset_are_rejected(char: str) -> None:
    body = SCHNORR_TN.split(":")[1]
    assert _error_code("KAS", "kaspa", "kaspatest:" + body[:5] + char + body[6:]) == "invalid_kaspa_address"


def test_kaspa_wrong_payload_lengths_are_rejected() -> None:
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(range(1, 32)))) == "invalid_payload_length"  # 31 bytes
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(range(1, 34)))) == "invalid_payload_length"  # 33 bytes
    assert _error_code("KAS", "kaspa", _kaspa(1, bytes(range(1, 33)))) == "invalid_payload_length"  # ECDSA needs 33
    assert _error_code("KAS", "kaspa", _kaspa(8, bytes(range(1, 34)))) == "invalid_payload_length"  # P2SH needs 32
    assert _error_code("KAS", "kaspa", _kaspa(0, b"")) == "invalid_payload_length"


def test_kaspa_all_zero_payloads_are_rejected() -> None:
    assert _error_code("KAS", "kaspa", _kaspa(0, bytes(32))) == "zero_address"
    assert _error_code("KAS", "kaspa", _kaspa(1, bytes(33))) == "zero_address"
    assert _error_code("KAS", "kaspa", _kaspa(8, bytes(32))) == "zero_address"


@pytest.mark.parametrize("version", [2, 3, 7, 9, 255])
def test_kaspa_unsupported_versions_are_rejected(version: int) -> None:
    assert _error_code("KAS", "kaspa", _kaspa(version, bytes(range(1, 33)))) == "unsupported_address_version"


def test_kaspa_nonzero_padding_bits_are_rejected() -> None:
    values = [0] * 53  # 53 * 5 = 265 bits = 33 bytes + 1 padding bit
    values[-1] = 1  # sets the padding bit
    values[1] = 1
    assert _error_code("KAS", "kaspa", _kaspa_from_values("kaspatest", values)) == "invalid_kaspa_address"
    # five or more padding bits (an extra full 5-bit group) is also non-canonical
    extra = [0] * 54
    extra[1] = 1
    assert _error_code("KAS", "kaspa", _kaspa_from_values("kaspatest", extra)) == "invalid_kaspa_address"


# ---------------------------------------------------------------------------------------------- EVM (Base, BNB)

EVM_RAILS = [("USDC", "base"), ("USDT", "base"), ("USDT", "bnb")]


@pytest.mark.parametrize(("asset", "chain"), EVM_RAILS)
@pytest.mark.parametrize("vector", EIP55_VECTORS)
def test_evm_official_eip55_vectors_are_accepted(asset: str, chain: str, vector: str) -> None:
    assert validate_settlement_address(asset, chain, vector).address == vector


@pytest.mark.parametrize(("asset", "chain"), EVM_RAILS)
@pytest.mark.parametrize("vector", EIP55_VECTORS)
def test_evm_lowercase_and_uppercase_are_normalised_to_eip55(asset: str, chain: str, vector: str) -> None:
    assert validate_settlement_address(asset, chain, "0x" + vector[2:].lower()).address == vector
    assert validate_settlement_address(asset, chain, "0x" + vector[2:].upper()).address == vector


@pytest.mark.parametrize("vector", EIP55_VECTORS)
def test_evm_bad_mixed_case_checksum_is_rejected(vector: str) -> None:
    flipped = _flip_case_of_first_letter(vector[2:])
    assert flipped not in {vector[2:].lower(), vector[2:].upper()}
    assert _error_code("USDC", "base", "0x" + flipped) == "invalid_checksum"
    assert _error_code("USDT", "bnb", "0x" + flipped) == "invalid_checksum"


def test_evm_every_single_letter_flip_is_caught() -> None:
    vector = EIP55_VECTORS[0]
    caught = 0
    for index in range(2, 42):
        if vector[index].isalpha():
            bad = vector[:index] + vector[index].swapcase() + vector[index + 1 :]
            assert _error_code("USDC", "base", bad) == "invalid_checksum"
            caught += 1
    assert caught >= 15


@pytest.mark.parametrize(
    "address",
    [
        "0x0000000000000000000000000000000000000000",
        "0x000000000000000000000000000000000000dead",
        "0x000000000000000000000000000000000000dEaD",
        "0x000000000000000000000000000000000000DEAD",
    ],
)
def test_evm_zero_and_burn_addresses_are_rejected(address: str) -> None:
    assert _error_code("USDC", "base", address) in {"zero_address", "burn_address"}
    assert _error_code("USDT", "bnb", address) in {"zero_address", "burn_address"}


@pytest.mark.parametrize(
    "address",
    [
        "5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",  # no 0x
        "0X5aaeb6053f3e94c9b9a09f33669435e7ef1beaed",  # upper-case prefix
        "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beae",  # 39 hex
        "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaedd",  # 41 hex
        "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaeg",  # non-hex
        "0x",
    ],
)
def test_evm_malformed_addresses_are_rejected(address: str) -> None:
    assert _error_code("USDC", "base", address) == "invalid_evm_address"


def test_evm_digit_only_address_is_accepted_unchanged() -> None:
    address = "0x1234567890123456789012345678901234567890"
    assert validate_settlement_address("USDT", "base", address).address == address


# ---------------------------------------------------------------------------------------------- Solana


@pytest.mark.parametrize("address", [SOLANA_USDC_MINT, SOLANA_USDT_MINT, SOLANA_WSOL])
@pytest.mark.parametrize("asset", ["USDC", "USDT"])
def test_solana_known_addresses_are_accepted(asset: str, address: str) -> None:
    assert validate_settlement_address(asset, "solana", address).address == address


def test_solana_leading_zero_bytes_survive_as_leading_ones() -> None:
    one = _b58encode(b"\x00" + bytes(range(1, 32)))
    two = _b58encode(b"\x00\x00" + bytes(range(1, 31)))
    assert one.startswith("1") and not one.startswith("11")
    assert two.startswith("11") and not two.startswith("111")
    for address in (one, two):
        assert validate_settlement_address("USDC", "solana", address).address == address


def test_solana_system_program_is_rejected() -> None:
    assert _error_code("USDC", "solana", "1" * 32) == "zero_address"
    assert _error_code("USDT", "solana", "1" * 32) == "zero_address"


@pytest.mark.parametrize("length", [1, 16, 31, 33, 64])
def test_solana_wrong_decoded_lengths_are_rejected(length: int) -> None:
    assert _error_code("USDC", "solana", _b58encode(bytes([7]) * length)) == "invalid_payload_length"


def test_solana_31_and_33_byte_payloads_with_leading_zeros_are_rejected() -> None:
    assert _error_code("USDC", "solana", "1" * 31) == "invalid_payload_length"
    assert _error_code("USDC", "solana", "1" * 33) == "invalid_payload_length"
    assert _error_code("USDC", "solana", _b58encode(b"\x00" * 30 + b"\x01")) == "invalid_payload_length"


@pytest.mark.parametrize("char", ["0", "O", "I", "l"])
def test_solana_non_base58_characters_are_rejected(char: str) -> None:
    assert _error_code("USDC", "solana", SOLANA_USDC_MINT[:10] + char + SOLANA_USDC_MINT[11:]) == "invalid_base58"


def test_solana_decode_round_trips_to_the_same_string() -> None:
    assert _b58encode(bytes.fromhex("00" * 3 + "ab" * 29)) == "111" + _b58encode(bytes.fromhex("ab" * 29))


# ---------------------------------------------------------------------------------------------- TRC-20


def test_trc20_valid_addresses_are_accepted() -> None:
    assert validate_settlement_address("USDT", "trc20", TRON_USDT_CONTRACT).address == TRON_USDT_CONTRACT
    own = _b58check(b"\x41" + bytes(range(1, 21)))
    assert own.startswith("T")
    assert validate_settlement_address("USDT", "trc20", own).address == own


def test_trc20_zero_and_burn_addresses_are_rejected() -> None:
    assert _b58check(b"\x41" + bytes(20)) == TRON_ZERO
    assert _b58check(b"\x41" + bytes(18) + b"\xde\xad") == TRON_BURN
    assert _error_code("USDT", "trc20", TRON_ZERO) == "zero_address"
    assert _error_code("USDT", "trc20", TRON_BURN) == "burn_address"


def test_trc20_bad_checksum_is_rejected() -> None:
    swapped = "2" if TRON_USDT_CONTRACT[-1] != "2" else "3"
    assert _error_code("USDT", "trc20", TRON_USDT_CONTRACT[:-1] + swapped) == "invalid_checksum"
    assert _error_code("USDT", "trc20", TRON_USDT_CONTRACT[:10] + "z" + TRON_USDT_CONTRACT[11:]) in {
        "invalid_checksum",
        "invalid_payload_length",
    }


def test_trc20_wrong_version_prefix_is_rejected() -> None:
    assert _error_code("USDT", "trc20", _b58check(b"\x42" + bytes(range(1, 21)))) == "invalid_version"
    assert _error_code("USDT", "trc20", _b58check(b"\x00" + bytes(range(1, 21)))) == "invalid_version"


def test_trc20_wrong_byte_length_is_rejected() -> None:
    assert _error_code("USDT", "trc20", _b58check(b"\x41" + bytes(range(1, 20)))) == "invalid_payload_length"
    assert _error_code("USDT", "trc20", _b58check(b"\x41" + bytes(range(1, 22)))) == "invalid_payload_length"
    assert _error_code("USDT", "trc20", SOLANA_USDC_MINT) == "invalid_payload_length"


@pytest.mark.parametrize("char", ["0", "O", "I", "l"])
def test_trc20_non_base58_characters_are_rejected(char: str) -> None:
    assert _error_code("USDT", "trc20", TRON_USDT_CONTRACT[:5] + char + TRON_USDT_CONTRACT[6:]) == "invalid_base58"


def test_addresses_do_not_cross_rails() -> None:
    assert _error_code("USDT", "trc20", EIP55_VECTORS[0]) == "invalid_base58"
    assert _error_code("USDC", "base", TRON_USDT_CONTRACT) == "invalid_evm_address"
    assert _error_code("USDC", "base", SOLANA_USDC_MINT) == "invalid_evm_address"
    assert _error_code("KAS", "kaspa", EIP55_VECTORS[0]) == "invalid_kaspa_address"
    assert _error_code("USDC", "solana", SCHNORR_TN) == "invalid_base58"


# ---------------------------------------------------------------------------------------------- hygiene / spoofing

HYGIENE_CASES = [
    (" ", "invalid_whitespace"),
    ("\n", "control_character"),
    ("\r", "control_character"),
    ("\t", "control_character"),
    ("\x00", "control_character"),
    ("\x1b", "control_character"),
    ("\x7f", "control_character"),
    ("\u200b", "invisible_character"),
    ("\u200e", "invisible_character"),
    ("\u2060", "invisible_character"),
    ("\ufeff", "invisible_character"),
    ("\u00a0", "invalid_whitespace"),
    ("\u2028", "invalid_whitespace"),
    ("\u0430", "non_ascii_character"),  # Cyrillic a
    ("\u0435", "non_ascii_character"),  # Cyrillic e
    ("\u0422", "non_ascii_character"),  # Cyrillic T
]


@pytest.mark.parametrize(("junk", "code"), HYGIENE_CASES)
def test_address_hygiene_rejects_junk_anywhere(junk: str, code: str) -> None:
    for address in (junk + SCHNORR_TN, SCHNORR_TN + junk, SCHNORR_TN[:12] + junk + SCHNORR_TN[12:]):
        assert _error_code("KAS", "kaspa", address) == code
    for asset, chain in EVM_RAILS:
        assert _error_code(asset, chain, EIP55_VECTORS[0] + junk) == code
    assert _error_code("USDC", "solana", junk + SOLANA_USDC_MINT) == code
    assert _error_code("USDT", "trc20", TRON_USDT_CONTRACT + junk) == code


@pytest.mark.parametrize(("junk", "code"), HYGIENE_CASES)
def test_asset_chain_and_network_hygiene(junk: str, code: str) -> None:
    assert _error_code(junk + "KAS", "kaspa", SCHNORR_TN) == code
    assert _error_code("KAS", "kaspa" + junk, SCHNORR_TN) == code
    assert _error_code("KAS", "kaspa", SCHNORR_TN, TN10 + junk) == code


def test_cyrillic_homoglyph_of_a_valid_tron_address_is_rejected() -> None:
    spoof = "\u0422" + TRON_USDT_CONTRACT[1:]  # Cyrillic Te for Latin T
    assert spoof != TRON_USDT_CONTRACT
    assert _error_code("USDT", "trc20", spoof) == "non_ascii_character"
    assert _error_code("KAS", "kaspa", SCHNORR_TN.replace("a", "\u0430", 1)) == "non_ascii_character"


def test_empty_and_oversized_inputs_are_rejected() -> None:
    assert _error_code("KAS", "kaspa", "") == "empty_input"
    assert _error_code("", "kaspa", SCHNORR_TN) == "empty_input"
    assert _error_code("KAS", "", SCHNORR_TN) == "empty_input"
    assert _error_code("KAS", "kaspa", SCHNORR_TN, "") == "empty_input"
    assert _error_code("KAS", "kaspa", "k" * 129) == "input_too_long"
    assert _error_code("USDC", "solana", "1" * 5000) == "input_too_long"
    assert _error_code("USDC", "base", "0x" + "a" * 10_000) == "input_too_long"
    assert _error_code("K" * 129, "kaspa", SCHNORR_TN) == "input_too_long"


def test_non_string_inputs_are_rejected_cleanly() -> None:
    bad: list[Any] = [None, 1, b"KAS", ["KAS"]]
    for value in bad:
        assert _error_code(value, "kaspa", SCHNORR_TN) == "invalid_input_type"
        assert _error_code("KAS", value, SCHNORR_TN) == "invalid_input_type"
        assert _error_code("KAS", "kaspa", value) == "invalid_input_type"
        assert _error_code("KAS", "kaspa", SCHNORR_TN, value) == "invalid_input_type"


# ---------------------------------------------------------------------------------------------- L1 settlement

TXID = "ab" * 32
OTHER_TXID = "cd" * 32


def _script_hex(address: str) -> str:
    script = pay_to_address_script(Address(address))
    return f"{int(script.version):04x}{str(script.script).lower()}"


def _utxo(txid: str, index: int, amount: int, address: str) -> dict[str, Any]:
    return {
        "address": address,
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": _script_hex(address),
            "blockDaaScore": 1000 + index,
            "isCoinbase": False,
        },
    }


class FakeEngine:
    """The slice of KaspaEngine the verifier uses: utxos_for_address (and optionally a network attribute)."""

    def __init__(self, entries: object = None, *, error: Exception | None = None, network: str | None = None) -> None:
        self.entries: Any = [] if entries is None else entries
        self.error = error
        self.calls: list[str] = []
        self.network = TN10 if network is None else network

    async def utxos_for_address(self, address: str) -> Any:
        self.calls.append(address)
        if self.error is not None:
            raise self.error
        return self.entries


async def _verify(engine: Any, **overrides: Any) -> L1SettlementVerification:
    params: dict[str, Any] = {
        "expected_address": SCHNORR_TN,
        "min_amount_sompi": 100,
        "kaspa_engine": engine,
    }
    params.update(overrides)
    txid = params.pop("txid", TXID)
    return await verify_pay_l1_settlement(txid, **params)


async def test_exact_payment_verifies() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine)
    assert result == L1SettlementVerification(
        verified=True,
        txid=TXID,
        paid_sompi=100,
        expected_address=SCHNORR_TN,
        confirmations_or_accepted=True,
        reason="verified",
        min_block_daa_score=1000,
    )
    assert engine.calls == [SCHNORR_TN]


async def test_overpayment_verifies_and_reports_the_amount_paid() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 1, 5_000, SCHNORR_TN)]))
    assert (result.verified, result.paid_sompi, result.reason) == (True, 5_000, "verified")


async def test_multiple_outputs_to_the_same_address_are_summed() -> None:
    entries = [_utxo(TXID, 0, 60, SCHNORR_TN), _utxo(TXID, 2, 40, SCHNORR_TN), _utxo(OTHER_TXID, 0, 9_999, SCHNORR_TN)]
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.paid_sompi) == (True, 100)


async def test_only_the_requested_transaction_counts_and_txid_match_is_case_insensitive() -> None:
    entries = [_utxo(TXID.upper(), 0, 100, SCHNORR_TN), _utxo(OTHER_TXID, 0, 1_000_000, SCHNORR_TN)]
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.paid_sompi) == (True, 100)


async def test_underpayment_is_reported_with_the_partial_amount() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, 99, SCHNORR_TN)]))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 99, "underpaid")
    assert result.confirmations_or_accepted is True


async def test_split_outputs_that_still_fall_short_are_underpaid() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, 50, SCHNORR_TN), _utxo(TXID, 1, 49, SCHNORR_TN)]))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 99, "underpaid")


async def test_outputs_paying_another_address_do_not_count() -> None:
    # the engine returned a UTXO of the txid that pays somebody else: wrong recipient, nothing credited
    result = await _verify(FakeEngine([_utxo(TXID, 0, 1_000, OTHER_TN)]))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 0, "wrong_recipient")
    assert result.confirmations_or_accepted is False


async def test_foreign_output_does_not_inflate_a_genuine_underpayment() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, 10, SCHNORR_TN), _utxo(TXID, 1, 1_000, OTHER_TN)]))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 10, "underpaid")


@pytest.mark.parametrize("entries", [None, [], [_utxo(OTHER_TXID, 0, 500, SCHNORR_TN)]])
async def test_missing_transaction_is_tx_not_found(entries: object) -> None:
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 0, "tx_not_found")
    assert result.confirmations_or_accepted is False


@pytest.mark.parametrize(
    "txid",
    [
        "AB" * 32,
        "ab" * 31,
        "ab" * 33,
        "zz" * 32,
        " " + "ab" * 32,
        "ab" * 32 + "\n",
        "",
        "ab" * 31 + "\u0430a",
        "0x" + "ab" * 31,
    ],
)
async def test_malformed_txid_is_rejected_without_calling_the_node(txid: str) -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, txid=txid)
    assert (result.verified, result.reason, result.paid_sompi) == (False, "invalid_txid", 0)
    assert engine.calls == []


async def test_non_string_txid_is_rejected() -> None:
    result = await _verify(FakeEngine(), txid=None)
    assert (result.verified, result.reason, result.txid) == (False, "invalid_txid", "")


@pytest.mark.parametrize(
    "address",
    [
        SCHNORR_MAIN,
        SCHNORR_TN[:-1] + "q",
        SCHNORR_TN.upper(),
        " " + SCHNORR_TN,
        "",
        EIP55_VECTORS[0],
        TRON_USDT_CONTRACT,
    ],
)
async def test_invalid_expected_address_is_rejected_without_calling_the_node(address: str) -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, expected_address=address)
    assert (result.verified, result.reason) == (False, "invalid_expected_address")
    assert engine.calls == []


@pytest.mark.parametrize("amount", [0, -1, -100, True, False, 1.5, "100", None])
async def test_invalid_min_amount_is_rejected(amount: object) -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, min_amount_sompi=amount)
    assert (result.verified, result.reason) == (False, "invalid_min_amount")
    assert engine.calls == []


async def test_min_amount_of_one_sompi_is_allowed() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, 1, SCHNORR_TN)]), min_amount_sompi=1)
    assert (result.verified, result.paid_sompi) == (True, 1)


async def test_unsupported_expected_network_is_a_network_mismatch() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, expected_network="kaspa:testnet-11")
    assert (result.verified, result.reason) == (False, "network_mismatch")
    assert engine.calls == []


async def test_engine_on_another_network_is_a_network_mismatch() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)], network="kaspa:mainnet")
    result = await _verify(engine)
    assert (result.verified, result.reason) == (False, "network_mismatch")
    assert engine.calls == []


async def test_testnet_expected_address_on_mainnet_is_refused_before_any_lookup() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)], network="kaspa:mainnet")
    result = await _verify(engine, expected_network="kaspa:mainnet")
    assert (result.verified, result.reason) == (False, "invalid_expected_address")
    assert engine.calls == []


async def test_mainnet_engine_and_mainnet_address_verify() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_MAIN)], network="kaspa:mainnet")
    result = await _verify(engine, expected_address=SCHNORR_MAIN, expected_network="kaspa:mainnet")
    assert (result.verified, result.reason, result.paid_sompi) == (True, "verified", 100)


async def test_tn10_engine_never_verifies_a_mainnet_payment() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_MAIN)], network=TN10)
    result = await _verify(engine, expected_address=SCHNORR_MAIN, expected_network="kaspa:mainnet")
    assert (result.verified, result.reason) == (False, "network_mismatch")


async def test_engine_on_tn10_passes_the_network_check() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)], network=TN10)
    assert (await _verify(engine)).verified is True


async def test_real_engine_settings_network_is_honoured() -> None:
    class SettingsHolder:
        def __init__(self, network: str) -> None:
            self._settings = Settings(
                kasgate_treasury_address=SCHNORR_TN,
                encryption_key="k" * 44,
                database_url="sqlite+aiosqlite://",
                redis_url="redis://localhost:6379/0",
                kaspa_network=network,
            )

        async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
            return [_utxo(TXID, 0, 100, SCHNORR_TN)]

    assert (await _verify(SettingsHolder(TN10))).verified is True


async def test_node_errors_are_reported_not_raised() -> None:
    unavailable = await _verify(FakeEngine(error=RpcUnavailableError("node down")))
    assert (unavailable.verified, unavailable.reason) == (False, "rpc_unavailable")
    rejected = await _verify(FakeEngine(error=PaymentVerificationError("tx_rejected", "nope")))
    assert (rejected.verified, rejected.reason) == (False, "engine_error")
    crashed = await _verify(FakeEngine(error=RuntimeError("boom")))
    assert (crashed.verified, crashed.reason) == (False, "engine_error")


@pytest.mark.parametrize(
    "entries",
    [
        "not a list",
        {"entries": []},
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": True, "scriptPublicKey": "0000"}}],
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": "100", "scriptPublicKey": "0000"}}],
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": -5, "scriptPublicKey": "0000ac"}}],
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": 100}}],
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": 100, "scriptPublicKey": "zz"}}],
    ],
)
async def test_malformed_node_replies_are_an_engine_error(entries: object) -> None:
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.reason, result.paid_sompi) == (False, "engine_error", 0)


async def test_irrelevant_garbage_entries_are_skipped() -> None:
    entries: list[Any] = ["x", None, {}, {"outpoint": "nope"}, _utxo(TXID, 0, 100, SCHNORR_TN)]
    assert (await _verify(FakeEngine(entries))).verified is True


async def test_script_public_key_dict_form_is_understood() -> None:
    script = pay_to_address_script(Address(SCHNORR_TN))
    entry = _utxo(TXID, 0, 100, SCHNORR_TN)
    entry["utxoEntry"]["scriptPublicKey"] = {"version": int(script.version), "script": str(script.script)}
    assert (await _verify(FakeEngine([entry]))).verified is True


async def test_p2sh_and_ecdsa_expected_addresses_verify() -> None:
    for address in (P2SH_TN, ECDSA_TN):
        result = await _verify(FakeEngine([_utxo(TXID, 0, 100, address)]), expected_address=address)
        assert (result.verified, result.expected_address) == (True, address)


async def test_verification_model_is_frozen_strict_and_flags_match_reason() -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)]))
    with pytest.raises(ValueError):  # noqa: PT011
        result.verified = False  # type: ignore[misc]
    with pytest.raises(ValueError):  # noqa: PT011
        L1SettlementVerification.model_validate({**result.model_dump(), "paid_sompi": "100"})
    assert result.verified == (result.reason == "verified")


# ---------------------------------------------------------------------------------------------- QA round 1 fixes


@pytest.mark.parametrize("n", list(range(10)))
def test_evm_zero_and_precompile_addresses_are_rejected(n: int) -> None:
    address = "0x" + f"{n:040x}"
    assert _error_code("USDC", "base", address) == "zero_address"
    assert _error_code("USDT", "bnb", "0x" + f"{n:040x}".upper()) == "zero_address"


@pytest.mark.parametrize(
    "address",
    [
        "0x" + "0" * 36 + "dead",
        "0xdead" + "0" * 36,
        "0x" + "f" * 40,
        "0xDEAD" + "0" * 36,
    ],
)
def test_evm_extended_burn_addresses_are_rejected(address: str) -> None:
    assert _error_code("USDC", "base", address) == "burn_address"
    assert _error_code("USDT", "bnb", address) == "burn_address"


@pytest.mark.parametrize(
    "address",
    [
        "1nc1nerator11111111111111111111111111111111",
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
        "Sysvar1111111111111111111111111111111111111",
    ],
)
def test_solana_program_and_burn_addresses_are_rejected(address: str) -> None:
    assert len(_b58decode_len(address)) == 32
    assert _error_code("USDC", "solana", address) == "burn_address"
    assert _error_code("USDT", "solana", address) == "burn_address"


def _b58decode_len(value: str) -> bytes:
    number = 0
    for char in value:
        number = number * 58 + _BASE58.index(char)
    leading = len(value) - len(value.lstrip("1"))
    return b"\x00" * leading + number.to_bytes((number.bit_length() + 7) // 8, "big")


@pytest.mark.parametrize(
    ("address", "code"),
    [
        ("T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb", "zero_address"),
        ("T9yD14Nj9j7xAB4dbGeiX9h8upfCg3PBbY", "burn_address"),
        ("TLsV52sRDL79HXGGm9yzwKibb6BeruhUzy", "burn_address"),
    ],
)
def test_trc20_extended_burn_addresses_are_rejected(address: str, code: str) -> None:
    assert _error_code("USDT", "trc20", address) == code


def test_error_messages_never_echo_untrusted_asset_chain_or_network() -> None:
    marker = "ZzMarkerZz"
    for args in (
        (marker, "kaspa", SCHNORR_TN, TN10),
        ("KAS", marker, SCHNORR_TN, TN10),
        ("KAS", "kaspa", SCHNORR_TN, marker),
    ):
        with pytest.raises(SettlementAddressError) as info:
            validate_settlement_address(args[0], args[1], args[2], network=args[3])
        assert marker not in info.value.message
        assert marker not in str(info.value)
    with pytest.raises(SettlementAddressError) as info:
        validate_settlement_address("KAS", "base", SCHNORR_TN)
    assert "KAS" not in info.value.message


class NoNetworkEngine:
    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return [_utxo(TXID, 0, 100, SCHNORR_TN)]


class NetworkValueEngine(NoNetworkEngine):
    def __init__(self, value: object) -> None:
        self.network = value


@pytest.mark.parametrize("value", [None, 123, "", b"kaspa:testnet-10", True])
async def test_engine_network_that_is_not_a_matching_string_fails_closed(value: object) -> None:
    engine = NetworkValueEngine(value)
    result = await _verify(engine)
    assert (result.verified, result.reason) == (False, "network_mismatch")


async def test_engine_without_any_network_attribute_fails_closed() -> None:
    result = await _verify(NoNetworkEngine())
    assert (result.verified, result.reason) == (False, "network_mismatch")


async def test_engine_with_non_string_settings_network_fails_closed() -> None:
    class Holder(NoNetworkEngine):
        class _settings:  # noqa: N801
            kaspa_network = 10

    assert (await _verify(Holder())).reason == "network_mismatch"


async def test_huge_invalid_txid_and_address_are_not_echoed() -> None:
    huge = "a" * 20_000
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, txid=huge)
    assert result.reason == "invalid_txid"
    assert result.txid == "" and len(result.txid) <= MAX_INPUT_CHARS
    assert len(result.expected_address) <= MAX_INPUT_CHARS
    result = await _verify(engine, expected_address=huge)
    assert result.reason == "invalid_expected_address"
    assert result.expected_address == ""
    assert len(result.txid) <= MAX_INPUT_CHARS
    result = await _verify(engine, txid=huge, expected_address=huge)
    assert (result.txid, result.expected_address) == ("", "")


async def test_short_invalid_txid_is_blanked_too() -> None:
    result = await _verify(FakeEngine(), txid="XYZ")
    assert (result.reason, result.txid) == ("invalid_txid", "")


async def test_duplicate_outpoints_are_counted_once_and_distinct_indices_are_summed() -> None:
    duplicate = [_utxo(TXID, 0, 60, SCHNORR_TN), _utxo(TXID, 0, 60, SCHNORR_TN), _utxo(TXID, 0, 60, SCHNORR_TN)]
    result = await _verify(FakeEngine(duplicate))
    assert (result.verified, result.paid_sompi, result.reason) == (False, 60, "underpaid")
    distinct = [_utxo(TXID, 0, 60, SCHNORR_TN), _utxo(TXID, 0, 60, SCHNORR_TN), _utxo(TXID, 1, 40, SCHNORR_TN)]
    result = await _verify(FakeEngine(distinct))
    assert (result.verified, result.paid_sompi, result.reason) == (True, 100, "verified")


async def test_duplicate_foreign_outpoints_do_not_change_the_outcome() -> None:
    entries = [_utxo(TXID, 0, 100, SCHNORR_TN), _utxo(TXID, 3, 5, OTHER_TN), _utxo(TXID, 3, 5, OTHER_TN)]
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.paid_sompi) == (True, 100)


@pytest.mark.parametrize(
    "entries",
    [
        [{"outpoint": {"transactionId": TXID}, "utxoEntry": {"amount": 100, "scriptPublicKey": "0000ac"}}],
        [{"outpoint": {"transactionId": TXID, "index": -1}, "utxoEntry": {"amount": 100, "scriptPublicKey": "0000ac"}}],
        [
            {
                "outpoint": {"transactionId": TXID, "index": True},
                "utxoEntry": {"amount": 100, "scriptPublicKey": "0000ac"},
            }
        ],
        [
            {
                "outpoint": {"transactionId": TXID, "index": "0"},
                "utxoEntry": {"amount": 100, "scriptPublicKey": "0000ac"},
            }
        ],
    ],
)
async def test_missing_or_bad_outpoint_index_is_an_engine_error(entries: object) -> None:
    result = await _verify(FakeEngine(entries))
    assert (result.verified, result.reason) == (False, "engine_error")


async def test_min_block_daa_score_is_the_minimum_across_matched_outputs() -> None:
    a = _utxo(TXID, 0, 60, SCHNORR_TN)
    b = _utxo(TXID, 1, 40, SCHNORR_TN)
    a["utxoEntry"]["blockDaaScore"] = 500
    b["utxoEntry"]["blockDaaScore"] = 300
    other = _utxo(OTHER_TXID, 0, 1, SCHNORR_TN)
    other["utxoEntry"]["blockDaaScore"] = 1
    result = await _verify(FakeEngine([a, b, other]))
    assert (result.verified, result.min_block_daa_score) == (True, 300)


async def test_min_block_daa_score_is_none_when_no_matched_output_reports_one() -> None:
    entry = _utxo(TXID, 0, 100, SCHNORR_TN)
    del entry["utxoEntry"]["blockDaaScore"]
    result = await _verify(FakeEngine([entry]))
    assert (result.verified, result.min_block_daa_score) == (True, None)
    missing = await _verify(FakeEngine([]))
    assert missing.min_block_daa_score is None


async def test_min_block_daa_score_parses_string_encoded_values_and_snake_case() -> None:
    a = _utxo(TXID, 0, 60, SCHNORR_TN)
    b = _utxo(TXID, 1, 40, SCHNORR_TN)
    a["utxoEntry"]["blockDaaScore"] = "700"
    del b["utxoEntry"]["blockDaaScore"]
    b["utxoEntry"]["block_daa_score"] = "650"
    result = await _verify(FakeEngine([a, b]))
    assert (result.verified, result.min_block_daa_score) == (True, 650)
    single = _utxo(TXID, 0, 100, SCHNORR_TN)
    single["utxoEntry"]["blockDaaScore"] = "42"
    assert (await _verify(FakeEngine([single]))).min_block_daa_score == 42


async def test_min_block_daa_score_ignores_outputs_without_the_field() -> None:
    a = _utxo(TXID, 0, 60, SCHNORR_TN)
    b = _utxo(TXID, 1, 40, SCHNORR_TN)
    a["utxoEntry"]["blockDaaScore"] = 900
    del b["utxoEntry"]["blockDaaScore"]
    assert (await _verify(FakeEngine([a, b]))).min_block_daa_score == 900


@pytest.mark.parametrize("bad", [True, False, -1, "-5", "12a", "1.5", 1.5, "", "٣"])
async def test_malformed_block_daa_score_is_an_engine_error(bad: object) -> None:
    entry = _utxo(TXID, 0, 100, SCHNORR_TN)
    entry["utxoEntry"]["blockDaaScore"] = bad
    result = await _verify(FakeEngine([entry]))
    assert (result.verified, result.reason) == (False, "engine_error")


async def test_underpaid_result_also_reports_min_block_daa_score() -> None:
    entry = _utxo(TXID, 0, 10, SCHNORR_TN)
    entry["utxoEntry"]["blockDaaScore"] = 77
    result = await _verify(FakeEngine([entry]))
    assert (result.reason, result.min_block_daa_score) == ("underpaid", 77)


async def test_min_amount_above_max_sompi_is_rejected() -> None:
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    assert (await _verify(engine, min_amount_sompi=MAX_SOMPI + 1)).reason == "invalid_min_amount"
    assert (await _verify(engine, min_amount_sompi=MAX_SOMPI)).reason == "underpaid"


@pytest.mark.parametrize("amount", [-1, MAX_SOMPI + 1, 10**30])
async def test_utxo_amount_outside_the_valid_range_is_an_engine_error(amount: int) -> None:
    result = await _verify(FakeEngine([_utxo(TXID, 0, amount, SCHNORR_TN)]))
    assert (result.verified, result.reason) == (False, "engine_error")


class SlowEngine:
    network = TN10

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.cancelled = False

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return [_utxo(TXID, 0, 100, SCHNORR_TN)]


async def test_engine_call_timeout_is_rpc_unavailable() -> None:
    engine = SlowEngine(5.0)
    result = await _verify(engine, timeout_s=0.05)
    assert (result.verified, result.reason) == (False, "rpc_unavailable")
    assert engine.cancelled is True


async def test_fast_engine_within_timeout_verifies() -> None:
    assert (await _verify(SlowEngine(0.0), timeout_s=5.0)).verified is True


@pytest.mark.parametrize("timeout", [0, -1, True, "5", None, float("inf"), float("nan")])
async def test_invalid_timeout_is_an_engine_error_without_calling_the_node(timeout: object) -> None:  # noqa: ASYNC109
    engine = FakeEngine([_utxo(TXID, 0, 100, SCHNORR_TN)])
    result = await _verify(engine, timeout_s=timeout)
    assert (result.verified, result.reason) == (False, "engine_error")
    assert engine.calls == []


def test_default_timeout_is_15_seconds() -> None:

    default = inspect.signature(verify_pay_l1_settlement).parameters["timeout_s"].default
    assert default == 15.0


# ------------------------------------------------------------------------------------- payer lookup (per network)


class _LookupResponse:
    def __init__(self, body: object) -> None:
        self.status_code = 200
        self._body = body

    def json(self) -> object:
        return self._body


class _LookupClient:
    def __init__(self, address: str) -> None:
        self.urls: list[str] = []
        self.address = address

    async def get(self, url: str, params: object = None) -> _LookupResponse:
        self.urls.append(url)
        return _LookupResponse({"inputs": [{"previous_outpoint_address": self.address}]})


async def test_payer_lookup_uses_the_mainnet_api_and_mainnet_prefix() -> None:
    from app.pay_addresses import lookup_payer_address

    client = _LookupClient(SCHNORR_MAIN)
    assert await lookup_payer_address(TXID, http_client=client, network="kaspa:mainnet") == SCHNORR_MAIN
    assert client.urls == [f"https://api.kaspa.org/transactions/{TXID}"]
    # A testnet payer address is never returned on mainnet (and vice versa).
    assert await lookup_payer_address(TXID, http_client=_LookupClient(SCHNORR_TN), network="kaspa:mainnet") is None
    assert await lookup_payer_address(TXID, http_client=_LookupClient(SCHNORR_MAIN), network=TN10) is None


async def test_payer_lookup_defaults_to_the_tn10_api() -> None:
    from app.pay_addresses import lookup_payer_address

    client = _LookupClient(SCHNORR_TN)
    assert await lookup_payer_address(TXID, http_client=client) == SCHNORR_TN
    assert client.urls == [f"https://api-tn10.kaspa.org/transactions/{TXID}"]
    assert await lookup_payer_address(TXID, http_client=client, network="kaspa:testnet-11") is None
