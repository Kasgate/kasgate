"""KasGate Pay (KCOS-19): settlement-address validation and Kaspa L1 settlement verification (mainnet and TN10).

Two public entry points:

* `validate_settlement_address(asset, chain, address, *, network)`: strict, canonicalising validation of a merchant's
  settlement target for one of the seven supported `(asset, chain)` rails. Every input is checked for hygiene first
  (whitespace, control characters, invisible and non-ASCII characters, size), then the address is validated with the
  chain's real checksum scheme: Kaspa Bech32 (40-bit polymod; the prefix must match the network: `kaspa:` on
  kaspa:mainnet, `kaspatest:` on kaspa:testnet-10; a cross-network address is refused), EVM EIP-55
  (Keccak-256), Solana Base58 (exactly 32 bytes) and Tron Base58Check (`0x41` + 20 bytes + double-SHA256 checksum).
* `verify_pay_l1_settlement(txid, ...)`: read-only proof that a Kaspa (mainnet or testnet-10) transaction paid at least
  `min_amount_sompi` to an expected address, using the gateway's `KaspaEngine` (`app.kaspa_engine`).

Nothing here signs, submits or moves funds. Supported networks: kaspa:mainnet and kaspa:testnet-10.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import unicodedata
from typing import Any, Final, Literal, get_args

from kaspa import Address, pay_to_address_script
from pydantic import BaseModel, ConfigDict

from app.payments import PaymentVerificationError, RpcUnavailableError

SettlementAsset = Literal["KAS", "KUSDT", "USDC", "USDT"]
SettlementChain = Literal["kaspa", "base", "solana", "bnb", "trc20"]

SUPPORTED_RAILS: frozenset[tuple[SettlementAsset, SettlementChain]] = frozenset(
    {
        ("KAS", "kaspa"),
        ("KUSDT", "kaspa"),
        ("USDC", "base"),
        ("USDC", "solana"),
        ("USDT", "bnb"),
        ("USDT", "trc20"),
        ("USDT", "base"),
        ("USDT", "solana"),
    }
)

TESTNET_10: Final = "kaspa:testnet-10"
MAINNET: Final = "kaspa:mainnet"
MAX_INPUT_CHARS: Final = 128
MAX_SOMPI: Final = (1 << 64) - 1
DEFAULT_TIMEOUT_S: Final = 15.0

_SETTLEMENT_ASSETS: Final[frozenset[str]] = frozenset(get_args(SettlementAsset))
_SETTLEMENT_CHAINS: Final[frozenset[str]] = frozenset(get_args(SettlementChain))
_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HEX_RE: Final = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


class SettlementAddressError(ValueError):
    """A settlement address (or one of its companion inputs) is not acceptable. `code` is machine readable."""

    code: str
    message: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ValidatedSettlementTarget(BaseModel):
    """A settlement target that passed `validate_settlement_address`. `address` is the canonical form."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    asset: SettlementAsset
    chain: SettlementChain
    address: str
    network: str


class L1SettlementVerification(BaseModel):
    """Outcome of `verify_pay_l1_settlement`. `verified` is True only when `reason == "verified"`.

    `confirmations_or_accepted` is True when the node's UTXO index (which only ever holds outputs of transactions
    accepted by consensus) showed the paying output: a boolean "accepted by the chain" flag, because the gateway's
    engine models acceptance as a boolean and never exposes a confirmation count.

    `min_block_daa_score` is the smallest `blockDaaScore` among the matched outputs paying `expected_address`, or None
    when none of them reports one (or when nothing matched).
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    verified: bool
    txid: str
    paid_sompi: int
    expected_address: str
    confirmations_or_accepted: bool
    reason: str
    min_block_daa_score: int | None = None


# ---------------------------------------------------------------------------------------------- input hygiene


def _check_text(value: object, field: str) -> str:
    """Reject anything but a short, plain-ASCII, whitespace-free, control-free, non-empty string."""
    if not isinstance(value, str):
        raise SettlementAddressError("invalid_input_type", f"{field} must be a string")
    if not value:
        raise SettlementAddressError("empty_input", f"{field} must not be empty")
    if len(value) > MAX_INPUT_CHARS:
        raise SettlementAddressError("input_too_long", f"{field} must be at most {MAX_INPUT_CHARS} characters")
    for char in value:
        code_point = ord(char)
        if code_point < 0x20 or code_point == 0x7F:
            raise SettlementAddressError("control_character", f"{field} contains a control character")
        if char.isspace():
            raise SettlementAddressError("invalid_whitespace", f"{field} must not contain whitespace")
        if unicodedata.category(char) in {"Cf", "Cc", "Zs", "Zl", "Zp"}:
            raise SettlementAddressError("invisible_character", f"{field} contains an invisible character")
        if code_point > 0x7F:
            raise SettlementAddressError("non_ascii_character", f"{field} must be plain ASCII")
    return value


# ---------------------------------------------------------------------------------------------- Kaspa Bech32

_KASPA_CHARSET: Final = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_KASPA_CHARSET_INDEX: Final = {char: index for index, char in enumerate(_KASPA_CHARSET)}
_KASPA_GENERATORS: Final = (0x98F2BC8E61, 0x79B76D99E2, 0xF33E5FB3C4, 0xAE2EABE2A8, 0x1E4F43E470)
_KASPA_CHECKSUM_CHARS: Final = 8
_KASPA_PAYLOAD_BYTES: Final = {0: 32, 1: 33, 8: 32}  # Schnorr pubkey, ECDSA pubkey, script hash
_KASPA_HRP_BY_NETWORK: Final = {TESTNET_10: "kaspatest", MAINNET: "kaspa"}


def _kaspa_polymod(values: list[int]) -> int:
    checksum = 1
    for value in values:
        top = checksum >> 35
        checksum = ((checksum & 0x07FFFFFFFF) << 5) ^ value
        for bit, generator in enumerate(_KASPA_GENERATORS):
            if (top >> bit) & 1:
                checksum ^= generator
    return checksum ^ 1


def _convert_5_to_8(values: list[int]) -> bytes | None:
    """Regroup 5-bit values into bytes. None unless the trailing padding is fewer than 5 bits and all zero."""
    accumulator = 0
    bits = 0
    out = bytearray()
    for value in values:
        accumulator = (accumulator << 5) | value
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((accumulator >> bits) & 0xFF)
        accumulator &= (1 << bits) - 1
    if bits >= 5 or accumulator != 0:
        return None
    return bytes(out)


def _validate_kaspa(address: str, network: str) -> str:
    prefix, separator, body = address.partition(":")
    if not separator or ":" in body:
        raise SettlementAddressError("invalid_kaspa_address", "a Kaspa address must look like '<prefix>:<payload>'")
    expected_prefix = _KASPA_HRP_BY_NETWORK[network]
    # Cross-network addresses are refused outright (a payment to them could never settle on this network).
    if prefix == "kaspa" and expected_prefix != "kaspa":
        raise SettlementAddressError(
            "mainnet_address_rejected", f"mainnet 'kaspa:' addresses are refused on {network}; use '{expected_prefix}:'"
        )
    if prefix == "kaspatest" and expected_prefix != "kaspatest":
        raise SettlementAddressError(
            "testnet_address_rejected",
            f"testnet 'kaspatest:' addresses are refused on {network}; use '{expected_prefix}:'",
        )
    if prefix != expected_prefix:
        raise SettlementAddressError("invalid_kaspa_prefix", f"a Kaspa address must start with '{expected_prefix}:'")
    if body != body.lower():
        raise SettlementAddressError("mixed_case_address", "a Kaspa address must be lowercase")
    if len(body) <= _KASPA_CHECKSUM_CHARS or any(char not in _KASPA_CHARSET_INDEX for char in body):
        raise SettlementAddressError("invalid_kaspa_address", "the Kaspa address payload is malformed")
    values = [_KASPA_CHARSET_INDEX[char] for char in body]
    if _kaspa_polymod([ord(char) & 0x1F for char in prefix] + [0] + values) != 0:
        raise SettlementAddressError("invalid_checksum", "the Kaspa address checksum does not match")
    payload = _convert_5_to_8(values[:-_KASPA_CHECKSUM_CHARS])
    if payload is None or not payload:
        raise SettlementAddressError("invalid_kaspa_address", "the Kaspa address payload padding is malformed")
    version, key = payload[0], payload[1:]
    expected_length = _KASPA_PAYLOAD_BYTES.get(version)
    if expected_length is None:
        raise SettlementAddressError("unsupported_address_version", f"unsupported Kaspa address version {version}")
    if len(key) != expected_length:
        raise SettlementAddressError(
            "invalid_payload_length", f"a version {version} Kaspa address carries {expected_length} bytes"
        )
    if not any(key):
        raise SettlementAddressError("zero_address", "the all-zero Kaspa payload is not a spendable address")
    return address


# ---------------------------------------------------------------------------------------------- EVM (EIP-55)

_KECCAK_ROUND_CONSTANTS: Final = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)  # fmt: skip
_KECCAK_ROTATIONS: Final = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)  # fmt: skip
_MASK64: Final = (1 << 64) - 1


def _rotl64(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (64 - shift))) & _MASK64 if shift else value


def _keccak_f1600(state: list[int]) -> None:
    """Keccak-f[1600] permutation in place. `state[x + 5 * y]` is lane (x, y)."""
    for round_constant in _KECCAK_ROUND_CONSTANTS:
        column = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20] for x in range(5)]
        for x in range(5):
            delta = column[(x - 1) % 5] ^ _rotl64(column[(x + 1) % 5], 1)
            for y in range(5):
                state[x + 5 * y] ^= delta
        moved = [0] * 25
        for x in range(5):
            for y in range(5):
                moved[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl64(state[x + 5 * y], _KECCAK_ROTATIONS[x][y])
        for y in range(5):
            row = moved[5 * y : 5 * y + 5]
            for x in range(5):
                state[x + 5 * y] = row[x] ^ (~row[(x + 1) % 5] & row[(x + 2) % 5] & _MASK64)
        state[0] ^= round_constant


def keccak256(data: bytes) -> bytes:
    """Original Keccak-256 (domain byte 0x01), as Ethereum uses it: NOT NIST `hashlib.sha3_256` (0x06)."""
    rate = 136
    padded = bytearray(data)
    padded.append(0x01)
    padded.extend(b"\x00" * (-len(padded) % rate))
    padded[-1] |= 0x80
    state = [0] * 25
    for offset in range(0, len(padded), rate):
        block = padded[offset : offset + rate]
        for lane in range(rate // 8):
            state[lane] ^= int.from_bytes(block[8 * lane : 8 * lane + 8], "little")
        _keccak_f1600(state)
    return b"".join(lane.to_bytes(8, "little") for lane in state[:4])


_EVM_RE: Final = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EVM_REFUSED: Final = {
    **{f"{n:040x}": "zero_address" for n in range(10)},  # the zero address and the precompiles 0x01..0x09
    "0" * 36 + "dead": "burn_address",
    "dead" + "0" * 36: "burn_address",
    "f" * 40: "burn_address",
}


def eip55_checksum(address_hex: str) -> str:
    """The EIP-55 mixed-case form of 40 hex characters (no `0x` prefix)."""
    lowered = address_hex.lower()
    digest = keccak256(lowered.encode("ascii")).hex()
    return "".join(
        char.upper() if char.isalpha() and int(digest[index], 16) >= 8 else char for index, char in enumerate(lowered)
    )


def _validate_evm(address: str) -> str:
    if not _EVM_RE.fullmatch(address):
        raise SettlementAddressError("invalid_evm_address", "an EVM address is '0x' followed by 40 hex characters")
    body = address[2:]
    refused = _EVM_REFUSED.get(body.lower())
    if refused is not None:
        raise SettlementAddressError(refused, "the zero and burn addresses are not valid settlement targets")
    canonical = eip55_checksum(body)
    letters = [char for char in body if char.isalpha()]
    mixed_case = any(char.islower() for char in letters) and any(char.isupper() for char in letters)
    if mixed_case and body != canonical:
        raise SettlementAddressError("invalid_checksum", "the EIP-55 checksum does not match")
    return "0x" + canonical


# ---------------------------------------------------------------------------------------------- Solana / Tron

_BASE58_ALPHABET: Final = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX: Final = {char: index for index, char in enumerate(_BASE58_ALPHABET)}
_TRON_VERSION: Final = 0x41
_TRON_REFUSED: Final = {
    bytes([_TRON_VERSION]) + b"\x00" * 20: "zero_address",
    bytes([_TRON_VERSION]) + b"\x00" * 18 + b"\xde\xad": "burn_address",
    bytes([_TRON_VERSION]) + bytes.fromhex("77944d19c052b73ee2286823aa83f8138cb7032f"): "burn_address",
}
_SOLANA_REFUSED: Final = frozenset(
    {
        "11111111111111111111111111111111",  # System Program
        "1nc1nerator11111111111111111111111111111111",  # Incinerator
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",  # SPL Token
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",  # Token-2022
        "Sysvar1111111111111111111111111111111111111",  # Sysvar cluster
    }
)


def _base58_decode(value: str) -> bytes | None:
    """Strict Base58 decode keeping each leading '1' as one zero byte. None on any foreign character."""
    number = 0
    for char in value:
        digit = _BASE58_INDEX.get(char)
        if digit is None:
            return None
        number = number * 58 + digit
    leading_zeros = len(value) - len(value.lstrip("1"))
    return b"\x00" * leading_zeros + number.to_bytes((number.bit_length() + 7) // 8, "big")


def _validate_solana(address: str) -> str:
    raw = _base58_decode(address)
    if raw is None:
        raise SettlementAddressError("invalid_base58", "a Solana address uses only the Base58 alphabet")
    if len(raw) != 32:
        raise SettlementAddressError("invalid_payload_length", "a Solana address decodes to exactly 32 bytes")
    if not any(raw):
        raise SettlementAddressError("zero_address", "the Solana system program address is not a settlement target")
    if address in _SOLANA_REFUSED:
        raise SettlementAddressError("burn_address", "this Solana program or burn address is not a settlement target")
    return address


def _validate_tron(address: str) -> str:
    raw = _base58_decode(address)
    if raw is None:
        raise SettlementAddressError("invalid_base58", "a TRC-20 address uses only the Base58 alphabet")
    if len(raw) != 25:
        raise SettlementAddressError("invalid_payload_length", "a TRC-20 address decodes to exactly 25 bytes")
    payload, checksum = raw[:21], raw[21:]
    if payload[0] != _TRON_VERSION:
        raise SettlementAddressError("invalid_version", "a TRC-20 address carries the 0x41 version byte")
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != checksum:
        raise SettlementAddressError("invalid_checksum", "the Base58Check checksum does not match")
    refused = _TRON_REFUSED.get(payload)
    if refused is not None:
        raise SettlementAddressError(refused, "the zero and burn addresses are not valid settlement targets")
    return address


# ---------------------------------------------------------------------------------------------- public validator


def validate_settlement_address(
    asset: str, chain: str, address: str, *, network: str = TESTNET_10
) -> ValidatedSettlementTarget:
    """Validate `address` for the `(asset, chain)` rail and return the canonical target.

    Raises `SettlementAddressError` (never another exception type for bad input). `network` must be
    "kaspa:mainnet" or "kaspa:testnet-10"; a Kaspa address must carry that network's prefix.
    """
    asset = _check_text(asset, "asset")
    chain = _check_text(chain, "chain")
    address = _check_text(address, "address")
    network = _check_text(network, "network")
    if asset not in _SETTLEMENT_ASSETS:
        raise SettlementAddressError("unsupported_asset", "unsupported settlement asset")
    if chain not in _SETTLEMENT_CHAINS:
        raise SettlementAddressError("unsupported_chain", "unsupported settlement chain")
    if (asset, chain) not in SUPPORTED_RAILS:
        raise SettlementAddressError("unsupported_rail", "this asset and chain pair is not a supported settlement rail")
    if network not in _KASPA_HRP_BY_NETWORK:
        raise SettlementAddressError(
            "unsupported_network", "unsupported network; only kaspa:mainnet and kaspa:testnet-10 are supported"
        )
    if (asset, chain) == ("KUSDT", "kaspa") and network != TESTNET_10:
        raise SettlementAddressError("unsupported_rail", "kusdt:kaspa is supported on kaspa:testnet-10 only")
    if chain == "kaspa":
        canonical = _validate_kaspa(address, network)
        if asset == "KUSDT":
            from app.settlement_verifier._common import KASPA_TESTNET_10
            from app.settlement_verifier.kusdt_l1 import decode_kaspa_merchant_owner

            try:
                decode_kaspa_merchant_owner(canonical, network=KASPA_TESTNET_10)
            except Exception as exc:
                raise SettlementAddressError(
                    "invalid_kaspa_address",
                    f"kusdt:kaspa requires a kaspatest: P2PK Schnorr or P2SH address: {exc}",
                ) from None
    elif chain in {"base", "bnb"}:
        canonical = _validate_evm(address)
    elif chain == "solana":
        canonical = _validate_solana(address)
    else:
        canonical = _validate_tron(address)
    return ValidatedSettlementTarget.model_validate(
        {"asset": asset, "chain": chain, "address": canonical, "network": network}
    )


# ---------------------------------------------------------------------------------------------- L1 verification


def _safe_echo(value: object) -> str:
    """Echo an input only when it is a short string; anything else (including huge attacker strings) becomes ''."""
    return value if isinstance(value, str) and len(value) <= MAX_INPUT_CHARS else ""


def _result(
    reason: str,
    txid: object,
    expected_address: object,
    *,
    paid_sompi: int = 0,
    accepted: bool = False,
    min_block_daa_score: int | None = None,
) -> L1SettlementVerification:
    return L1SettlementVerification(
        verified=reason == "verified",
        txid="" if reason == "invalid_txid" else _safe_echo(txid),
        paid_sompi=paid_sompi,
        expected_address="" if reason == "invalid_expected_address" else _safe_echo(expected_address),
        confirmations_or_accepted=accepted,
        reason=reason,
        min_block_daa_score=min_block_daa_score,
    )


def _engine_network(kaspa_engine: Any) -> str | None:
    """The engine's configured network when it exposes one as a string (public attributes first, then settings).

    None means the network could not be determined; callers must treat that as a mismatch (fail closed).
    """
    for holder, name in (
        (kaspa_engine, "network"),
        (kaspa_engine, "kaspa_network"),
        (getattr(kaspa_engine, "_settings", None), "kaspa_network"),
    ):
        value = getattr(holder, name, None)
        if isinstance(value, str):
            return value
    return None


def _expected_script(address: str) -> tuple[int, str]:
    script = pay_to_address_script(Address(address))
    return int(script.version), str(script.script).lower()


def _parse_script(value: object) -> tuple[int, str] | None:
    """A UTXO's script public key as (version, script_hex): the RPC form is hex with a 2-byte big-endian version."""
    if isinstance(value, dict):
        version, script = value.get("version", 0), value.get("script")
        if isinstance(version, bool) or not isinstance(version, int) or not isinstance(script, str) or not script:
            return None
        return version, script.lower()
    if isinstance(value, str) and len(value) > 4 and _HEX_RE.fullmatch(value):
        return int(value[:4], 16), value[4:].lower()
    return None


def _block_daa_score(utxo: object) -> tuple[bool, int | None]:
    """`(ok, score)` of a UTXO's `blockDaaScore` / `block_daa_score`.

    Missing or None -> `(True, None)`. Accepts a non-negative int or a base-10 digit string (Kaspa RPC may send
    u64 as either). Anything else (bool, negative, non-digit text, oversized) -> `(False, None)`.
    """
    if not isinstance(utxo, dict):
        return True, None
    raw = utxo.get("blockDaaScore")
    if raw is None:
        raw = utxo.get("block_daa_score")
    if raw is None:
        return True, None
    if isinstance(raw, bool):
        return False, None
    if isinstance(raw, int):
        return (True, raw) if 0 <= raw <= MAX_SOMPI else (False, None)
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 20:
        value = int(raw)
        return (True, value) if value <= MAX_SOMPI else (False, None)
    return False, None


def _section(entry: object, outer: str, inner: str) -> Any:
    section = entry.get(outer) if isinstance(entry, dict) else None
    return section.get(inner) if isinstance(section, dict) else None


async def verify_pay_l1_settlement(
    txid: str,
    *,
    expected_address: str,
    min_amount_sompi: int,
    kaspa_engine: Any,
    expected_network: str = TESTNET_10,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> L1SettlementVerification:
    """Check that transaction `txid` paid at least `min_amount_sompi` to `expected_address` on testnet-10.

    Read-only, and UTXO-set only (approved for TN10 v1): uses `kaspa_engine.utxos_for_address(expected_address)`,
    the node's UTXO index, which holds only outputs of transactions accepted by consensus (so
    `confirmations_or_accepted` is True whenever anything is summed) and only while they are unspent. The engine
    has no transaction-by-id lookup, so a transaction that is unknown, still in the mempool, already spent onward
    (swept), or that pays someone else is reported as `tx_not_found`. That is deliberate: callers verify once, at
    confirmation time, before any sweep, and never re-verify afterwards. `wrong_recipient` is reserved for UTXO
    entries of `txid` whose script does not belong to the expected address.

    The engine's network must be discoverable and equal `expected_network`; if it cannot be determined the result
    is `network_mismatch` (fail closed). `timeout_s` bounds the engine call; a timeout is `rpc_unavailable`.

    Never raises for bad input or node trouble: `reason` is one of `verified`, `invalid_txid`,
    `invalid_expected_address`, `invalid_min_amount`, `network_mismatch`, `tx_not_found`,
    `wrong_recipient`, `underpaid`, `rpc_unavailable`, `engine_error`.
    """
    if not isinstance(txid, str) or not _TXID_RE.fullmatch(txid):
        return _result("invalid_txid", txid, expected_address)
    try:
        target = validate_settlement_address("KAS", "kaspa", expected_address, network=expected_network)
    except SettlementAddressError as exc:
        reason = "network_mismatch" if exc.code == "unsupported_network" else "invalid_expected_address"
        return _result(reason, txid, expected_address)
    address = target.address
    if (
        isinstance(min_amount_sompi, bool)
        or not isinstance(min_amount_sompi, int)
        or not 1 <= min_amount_sompi <= MAX_SOMPI
    ):
        return _result("invalid_min_amount", txid, address)
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, int | float)
        or not timeout_s > 0
        or timeout_s == float("inf")
    ):
        return _result("engine_error", txid, address)
    if _engine_network(kaspa_engine) != expected_network:
        return _result("network_mismatch", txid, address)
    begin = getattr(kaspa_engine, "begin_served_nodes", None)
    if callable(begin):
        begin()  # 2-node confirmation: remember exactly which node serves the lookup below
    try:
        expected_script = _expected_script(address)
        entries = await asyncio.wait_for(kaspa_engine.utxos_for_address(address), timeout=timeout_s)
    except (TimeoutError, RpcUnavailableError):
        return _result("rpc_unavailable", txid, address)
    except Exception:
        return _result("engine_error", txid, address)
    if not isinstance(entries, list):
        return _result("engine_error", txid, address)
    paid = 0
    foreign = False
    paying: dict[int, tuple[int, Any]] = {}
    seen: set[tuple[str, int]] = set()
    daa_scores: list[int] = []
    for entry in entries:
        entry_txid = _section(entry, "outpoint", "transactionId")
        if not isinstance(entry_txid, str) or entry_txid.lower() != txid:
            continue
        index = _section(entry, "outpoint", "index")
        amount = _section(entry, "utxoEntry", "amount")
        script = _parse_script(_section(entry, "utxoEntry", "scriptPublicKey"))
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return _result("engine_error", txid, address)
        if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= MAX_SOMPI or script is None:
            return _result("engine_error", txid, address)
        key = (txid, index)
        if key in seen:
            continue
        seen.add(key)
        if script == expected_script:
            paid += amount
            paying[index] = (amount, script)
            ok, score = _block_daa_score(entry.get("utxoEntry") if isinstance(entry, dict) else None)
            if not ok:
                return _result("engine_error", txid, address)
            if score is not None:
                daa_scores.append(score)
        else:
            foreign = True
    if paid == 0:
        return _result("wrong_recipient" if foreign else "tx_not_found", txid, address)
    lowest = min(daa_scores) if daa_scores else None
    if paid < min_amount_sompi:
        return _result("underpaid", txid, address, paid_sompi=paid, accepted=True, min_block_daa_score=lowest)
    if getattr(kaspa_engine, "quorum_active", False) is True:
        # Pinned multi-node mode: an independent second node must report the same paying outputs before "verified".
        try:
            await kaspa_engine.confirm_outputs_on_quorum(txid, paying, allow_mempool=False)
        except PaymentVerificationError as exc:
            if getattr(exc, "code", None) == "quorum_disagreement":
                # An independent node reports different outputs: definitive, not retryable.
                return _result("quorum_disagreement", txid, address)
            return _result("rpc_unavailable", txid, address)
        except Exception:
            return _result("engine_error", txid, address)
    return _result("verified", txid, address, paid_sompi=paid, accepted=True, min_block_daa_score=lowest)


# ---------------------------------------------------------------- best-effort payer address (Wave 3 merchant ops)

PAYER_LOOKUP_API_BASE: Final = "https://api-tn10.kaspa.org"
PAYER_LOOKUP_API_BASES: Final = {TESTNET_10: PAYER_LOOKUP_API_BASE, MAINNET: "https://api.kaspa.org"}


def payer_address_from_transaction(body: object, *, network: str = TESTNET_10) -> str | None:
    """The first input's previous-outpoint address of a public-API transaction body, validated; None otherwise.

    Best effort only: a Kaspa transaction can spend inputs of several owners, so this is "who probably paid", used
    to pre-fill a refund destination; it is never a security decision."""
    if not isinstance(body, dict):
        return None
    inputs = body.get("inputs")
    if not isinstance(inputs, list) or not inputs or not isinstance(inputs[0], dict):
        return None
    address = inputs[0].get("previous_outpoint_address")
    if not isinstance(address, str):
        return None
    try:
        return validate_settlement_address("KAS", "kaspa", address, network=network).address
    except SettlementAddressError:
        return None


async def lookup_payer_address(
    txid: str,
    *,
    http_client: Any,
    base_url: str | None = None,
    timeout_s: float = 3.0,
    network: str = TESTNET_10,
) -> str | None:
    """Read-only GET of the network's public Kaspa REST API; never raises (None on any trouble)."""
    if not isinstance(txid, str) or not _TXID_RE.fullmatch(txid):
        return None
    if base_url is None:
        base_url = PAYER_LOOKUP_API_BASES.get(network)
        if base_url is None:
            return None
    try:
        async with asyncio.timeout(timeout_s):
            response = await http_client.get(
                f"{base_url.rstrip('/')}/transactions/{txid}",
                params={"inputs": "true", "outputs": "false", "resolve_previous_outpoints": "light"},
            )
        if response.status_code != 200:
            return None
        return payer_address_from_transaction(response.json(), network=network)
    except Exception:
        return None
