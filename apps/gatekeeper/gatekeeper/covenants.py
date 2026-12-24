"""Non-custodial covenant-backed pay-as-you-go rails for GateKeeper (testnet-10).

GateKeeper NEVER holds user private keys or vault funds. Funds remain in user-funded L1 covenant UTXOs
(Streaming Micro-Call Vaults and Compute-Credit Vouchers). This module provides:

- Pure BIP-340 Schnorr signature verification and domain-separated tagged-hash digests
- Fail-closed vault pre-flight checks (UTXO unspent, covenant ID match, remaining allowance, per-call and
  session budget caps, DAA close cut-off, RPC failure fail-closed)
- Per-vault asyncio.Lock serialization preventing double-counting under concurrent calls and close-vs-refund races
- Cumulative state tracking (strictly monotonic sequence, cumulative_settled_sompi, verified response_sha256)
- Close and refund paths (coop_close, unilateral seller batch_close before cut-off, buyer timeout refund)
  enforcing the 0.41 KAS (41_000_000 sompi) minimum vault close floor
- Transferable compute-credit vouchers bound to scoped agent keys within expiry
- Covenant health metrics (open vaults, accepted vouchers, closes, refunds, failed pre-flight checks)
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import struct
from dataclasses import dataclass
from typing import Annotated, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator

__all__ = [
    "BATCH_VOUCHER_TAG",
    "COMPUTE_DELEGATION_TAG",
    "COMPUTE_VOUCHER_TAG",
    "COOP_CLOSE_TAG",
    "COVENANT_FEE_PER_MILLE",
    "COVENANT_NETWORK",
    "COVENANT_NETWORK_BYTE",
    "DEFAULT_CLOSE_BUFFER_DAA",
    "DEFAULT_VAULT_TIMEOUT_DAA",
    "DIRECT_L1_CUTOFF_SOMPI",
    "MAX_FEE_BASE_SOMPI",
    "MAX_MINER_FEE_SOMPI",
    "MIN_OUT_SOMPI",
    "MIN_VAULT_CLOSE_SOMPI",
    "REFUND_TAG",
    "STREAMING_STATE_TAG",
    "ZERO_COVENANT_ID",
    "BatchCloseRequest",
    "CloseSettlementResult",
    "ComputeVoucherDelegation",
    "ComputeVoucherProof",
    "CoopCloseRequest",
    "CovenantError",
    "CovenantMetricsSnapshot",
    "CovenantPreflightError",
    "CovenantStateError",
    "CovenantVaultManager",
    "PreflightResult",
    "RefundRequest",
    "SettlementFigures",
    "StreamingVaultRecord",
    "StreamingVoucherProof",
    "VaultOpenRequest",
    "VaultStatus",
    "VaultUtxoProbe",
    "VaultUtxoStatus",
    "batch_voucher_digest",
    "compute_delegation_digest",
    "compute_voucher_digest",
    "coop_close_digest",
    "covenant_fee",
    "covenant_settlement_figures",
    "is_valid_xonly_pubkey",
    "public_key_from_secret",
    "refund_digest",
    "sign_schnorr",
    "streaming_state_digest",
    "tagged_hash",
    "verify_schnorr",
    "verify_schnorr_hex",
]

COVENANT_NETWORK: Final = "kaspa:testnet-10"
COVENANT_NETWORK_BYTE: Final = b"\x02"
MIN_OUT_SOMPI: Final = 20_000_000
MIN_VAULT_CLOSE_SOMPI: Final = 41_000_000
DIRECT_L1_CUTOFF_SOMPI: Final = 2_000_000_000
COVENANT_FEE_PER_MILLE: Final = 15
COVENANT_FEE_DENOMINATOR: Final = 1_000
MAX_MINER_FEE_SOMPI: Final = 2_000_000
MAX_SCRIPT_INT: Final = 2**63 - 1
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // COVENANT_FEE_PER_MILLE
DEFAULT_VAULT_TIMEOUT_DAA: Final = 864_000
DEFAULT_CLOSE_BUFFER_DAA: Final = 36_000
ZERO_COVENANT_ID: Final = "0" * 64

STREAMING_STATE_TAG: Final = "KasGate-Streaming-State-v1"
BATCH_VOUCHER_TAG: Final = "KasGate-Streaming-Vault-v1"
COOP_CLOSE_TAG: Final = "KasGate-Streaming-CoopClose-v1"
REFUND_TAG: Final = "KasGate-Streaming-Refund-v1"
COMPUTE_DELEGATION_TAG: Final = "KasGate-Compute-Delegation-v1"
COMPUTE_VOUCHER_TAG: Final = "KasGate-Compute-Voucher-v1"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_VAULT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STRICT = ConfigDict(strict=True, extra="forbid", frozen=True)

VaultStatus = Literal["open", "closed_coop", "closed_batch", "refunded"]
PositiveSompi = Annotated[StrictInt, Field(gt=0)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]

# --------------------------------------------------------------------------------------------------------------------
# Pure-Python BIP-340 Schnorr over secp256k1 (verification + reference signing for buyer SDK / tests)
# --------------------------------------------------------------------------------------------------------------------

_P: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G: Final = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)
_Point = tuple[int, int] | None


def tagged_hash(tag: str, message: bytes) -> bytes:
    """BIP-340 tagged hash: SHA256(SHA256(tag) || SHA256(tag) || message)."""
    th = hashlib.sha256(tag.encode("utf-8")).digest()
    return hashlib.sha256(th + th + message).digest()


def _point_add(p1: _Point, p2: _Point) -> _Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and y1 != y2:
        return None
    numerator, denominator = (3 * x1 * x1, 2 * y1) if p1 == p2 else (y2 - y1, x2 - x1)
    slope = (numerator * pow(denominator, _P - 2, _P)) % _P
    x3 = (slope * slope - x1 - x2) % _P
    return x3, (slope * (x1 - x3) - y1) % _P


def _point_mul(point: _Point, scalar: int) -> _Point:
    result: _Point = None
    addend = point
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _lift_x(x: int) -> _Point:
    if x >= _P:
        return None
    y_sq = (pow(x, 3, _P) + 7) % _P
    y = pow(y_sq, (_P + 1) // 4, _P)
    if pow(y, 2, _P) != y_sq:
        return None
    return x, y if y % 2 == 0 else _P - y


def is_valid_xonly_pubkey(pubkey_hex: str) -> bool:
    """True when pubkey_hex is 64 lowercase hex characters lifting to a valid secp256k1 point."""
    if not isinstance(pubkey_hex, str) or not _HEX64_RE.fullmatch(pubkey_hex):
        return False
    return _lift_x(int(pubkey_hex, 16)) is not None


def verify_schnorr(message: bytes, public_key: bytes, signature: bytes) -> bool:
    """Verify a 64-byte BIP-340 Schnorr signature over a 32-byte message by a 32-byte x-only pubkey."""
    if len(message) != 32 or len(public_key) != 32 or len(signature) != 64:
        return False
    point = _lift_x(int.from_bytes(public_key, "big"))
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    if point is None or r >= _P or s >= _N:
        return False
    challenge = int.from_bytes(tagged_hash("BIP0340/challenge", signature[:32] + public_key + message), "big") % _N
    candidate = _point_add(_point_mul(_G, s), _point_mul(point, _N - challenge))
    return candidate is not None and candidate[1] % 2 == 0 and candidate[0] == r


def verify_schnorr_hex(digest_hex: str, public_key_hex: str, signature_hex: str) -> bool:
    """Hex convenience wrapper for BIP-340 Schnorr verification."""
    if (
        not isinstance(digest_hex, str)
        or not isinstance(public_key_hex, str)
        or not isinstance(signature_hex, str)
        or not _HEX64_RE.fullmatch(digest_hex)
        or not _HEX64_RE.fullmatch(public_key_hex)
        or not _HEX128_RE.fullmatch(signature_hex)
    ):
        return False
    return verify_schnorr(bytes.fromhex(digest_hex), bytes.fromhex(public_key_hex), bytes.fromhex(signature_hex))


def public_key_from_secret(secret: bytes) -> bytes:
    """Derive the 32-byte BIP-340 x-only public key from a 32-byte secret key."""
    if len(secret) != 32:
        raise ValueError("secret key must be 32 bytes")
    d = int.from_bytes(secret, "big")
    if not 1 <= d < _N:
        raise ValueError("secret key out of range")
    point = _point_mul(_G, d)
    if point is None:
        raise ValueError("secret key out of range")
    return point[0].to_bytes(32, "big")


def sign_schnorr(message: bytes, secret: bytes, aux: bytes | None = None) -> bytes:
    """Produce a 64-byte BIP-340 Schnorr signature over a 32-byte digest (buyer-side / test helper)."""
    if len(message) != 32 or len(secret) != 32:
        raise ValueError("message and secret must be 32 bytes")
    aux_bytes = bytes(32) if aux is None else aux
    if len(aux_bytes) != 32:
        raise ValueError("aux must be 32 bytes")
    d0 = int.from_bytes(secret, "big")
    if not 1 <= d0 < _N:
        raise ValueError("secret key out of range")
    pub = _point_mul(_G, d0)
    if pub is None:
        raise ValueError("secret key out of range")
    d = d0 if pub[1] % 2 == 0 else _N - d0
    pub_x = pub[0].to_bytes(32, "big")
    t_int = d ^ int.from_bytes(tagged_hash("BIP0340/aux", aux_bytes), "big")
    nonce_bytes = tagged_hash("BIP0340/nonce", t_int.to_bytes(32, "big") + pub_x + message)
    k0 = int.from_bytes(nonce_bytes, "big") % _N
    if k0 == 0:
        raise ValueError("degenerate nonce")
    r_point = _point_mul(_G, k0)
    if r_point is None:
        raise ValueError("degenerate nonce")
    k = k0 if r_point[1] % 2 == 0 else _N - k0
    r_bytes = r_point[0].to_bytes(32, "big")
    e = int.from_bytes(tagged_hash("BIP0340/challenge", r_bytes + pub_x + message), "big") % _N
    s = (k + e * d) % _N
    return r_bytes + s.to_bytes(32, "big")


# --------------------------------------------------------------------------------------------------------------------
# Errors & strict validators
# --------------------------------------------------------------------------------------------------------------------


class CovenantError(Exception):
    """Base covenant error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CovenantPreflightError(CovenantError):
    """A fail-closed pre-flight check refused the vault or voucher before acceptance."""


class CovenantStateError(CovenantError):
    """A vault state transition, signature, close, or refund was rejected."""


def _require_network_byte(network: str) -> bytes:
    if network != COVENANT_NETWORK:
        raise CovenantError("wrong_network", f"only {COVENANT_NETWORK} is supported for covenants")
    return COVENANT_NETWORK_BYTE


def _require_strict_int(value: object, name: str, *, minimum: int = 0, maximum: int = MAX_SCRIPT_INT) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CovenantError("bad_type", f"{name} must be an integer (not bool)")
    if value < minimum or value > maximum:
        raise CovenantError("out_of_range", f"{name} must be between {minimum} and {maximum}")
    return value


def _require_hex64(value: str, name: str, *, forbid_zero: bool = False) -> bytes:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise CovenantError("bad_hex", f"{name} must be 64 lowercase hex characters")
    if forbid_zero and value == ZERO_COVENANT_ID:
        raise CovenantError("zero_covenant_id", f"{name} must not be all-zero")
    return bytes.fromhex(value)


def _require_pubkey(value: str, name: str) -> bytes:
    if not is_valid_xonly_pubkey(value):
        raise CovenantError("bad_pubkey", f"{name} must be a valid 32-byte BIP-340 x-only public key")
    return bytes.fromhex(value)


# --------------------------------------------------------------------------------------------------------------------
# Domain-separated digests & fee/settlement math
# --------------------------------------------------------------------------------------------------------------------


def streaming_state_digest(
    covenant_id: str,
    sequence: int,
    cumulative_settled_sompi: int,
    response_sha256: str,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest for per-call cumulative streaming vault state bound to response_sha256."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    seq = _require_strict_int(sequence, "sequence", minimum=1)
    settled = _require_strict_int(
        cumulative_settled_sompi, "cumulative_settled_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI
    )
    resp = _require_hex64(response_sha256, "response_sha256")
    payload = net + cov + struct.pack("<QQ", seq, settled) + resp
    return tagged_hash(STREAMING_STATE_TAG, payload)


def batch_voucher_digest(
    covenant_id: str,
    sequence: int,
    batch_calls: int,
    settled_sompi: int,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest matching streaming_vault.sil batch_close."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    seq = _require_strict_int(sequence, "sequence", minimum=1)
    calls = _require_strict_int(batch_calls, "batch_calls", minimum=1)
    settled = _require_strict_int(settled_sompi, "settled_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    payload = net + cov + struct.pack("<QQQ", seq, calls, settled)
    return tagged_hash(BATCH_VOUCHER_TAG, payload)


def coop_close_digest(
    covenant_id: str,
    final_sequence: int,
    settled_sompi: int,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest for cooperative close signed by both buyer and seller."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    seq = _require_strict_int(final_sequence, "final_sequence", minimum=0)
    settled = _require_strict_int(
        settled_sompi, "settled_sompi", minimum=MIN_VAULT_CLOSE_SOMPI, maximum=MAX_FEE_BASE_SOMPI
    )
    payload = net + cov + struct.pack("<QQ", seq, settled)
    return tagged_hash(COOP_CLOSE_TAG, payload)


def refund_digest(
    covenant_id: str,
    refund_sompi: int,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest for buyer timeout refund after expiry_daa."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    amount = _require_strict_int(refund_sompi, "refund_sompi", minimum=MIN_OUT_SOMPI, maximum=MAX_SCRIPT_INT)
    payload = net + cov + struct.pack("<Q", amount)
    return tagged_hash(REFUND_TAG, payload)


def compute_delegation_digest(
    covenant_id: str,
    agent_pubkey: str,
    max_amount_sompi: int,
    expiry_daa: int,
    scope_sha256: str,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest signed by the voucher holder to delegate a compute voucher to a scoped agent key."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    agent = _require_pubkey(agent_pubkey, "agent_pubkey")
    max_amt = _require_strict_int(max_amount_sompi, "max_amount_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    expiry = _require_strict_int(expiry_daa, "expiry_daa", minimum=1)
    scope = _require_hex64(scope_sha256, "scope_sha256")
    payload = net + cov + agent + struct.pack("<QQ", max_amt, expiry) + scope
    return tagged_hash(COMPUTE_DELEGATION_TAG, payload)


def compute_voucher_digest(
    covenant_id: str,
    agent_pubkey: str,
    seller_pubkey: str,
    amount_sompi: int,
    expiry_daa: int,
    response_sha256: str,
    *,
    network: str = COVENANT_NETWORK,
) -> bytes:
    """32-byte tagged digest signed by the delegated agent key to redeem a compute voucher."""
    net = _require_network_byte(network)
    cov = _require_hex64(covenant_id, "covenant_id", forbid_zero=True)
    agent = _require_pubkey(agent_pubkey, "agent_pubkey")
    seller = _require_pubkey(seller_pubkey, "seller_pubkey")
    amt = _require_strict_int(amount_sompi, "amount_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    expiry = _require_strict_int(expiry_daa, "expiry_daa", minimum=1)
    resp = _require_hex64(response_sha256, "response_sha256")
    payload = net + cov + agent + seller + struct.pack("<QQ", amt, expiry) + resp
    return tagged_hash(COMPUTE_VOUCHER_TAG, payload)


def covenant_fee(amount_sompi: int) -> int:
    """1.5% (15 per mille) covenant treasury fee with 0.2 KAS (20_000_000 sompi) floor."""
    amt = _require_strict_int(amount_sompi, "amount_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    return max((amt * COVENANT_FEE_PER_MILLE + COVENANT_FEE_DENOMINATOR - 1) // COVENANT_FEE_DENOMINATOR, MIN_OUT_SOMPI)


class SettlementFigures(BaseModel):
    """Exact L1 settlement output figures for a covenant close."""

    model_config = _STRICT

    settled_sompi: PositiveSompi
    seller_sompi: PositiveSompi
    treasury_fee_sompi: NonNegativeInt
    buyer_change_sompi: NonNegativeInt
    miner_fee_sompi: NonNegativeInt


def covenant_settlement_figures(
    capacity_sompi: int,
    settled_sompi: int,
    *,
    max_miner_fee_sompi: int = MAX_MINER_FEE_SOMPI,
) -> SettlementFigures:
    """Compute exact seller, treasury, and buyer change outputs, enforcing the 0.41 KAS minimum close floor."""
    cap = _require_strict_int(
        capacity_sompi, "capacity_sompi", minimum=MIN_VAULT_CLOSE_SOMPI, maximum=MAX_FEE_BASE_SOMPI
    )
    settled = _require_strict_int(settled_sompi, "settled_sompi", minimum=0, maximum=MAX_FEE_BASE_SOMPI)
    miner_allow = _require_strict_int(max_miner_fee_sompi, "max_miner_fee_sompi", minimum=0, maximum=cap)
    if settled < MIN_VAULT_CLOSE_SOMPI:
        raise CovenantStateError(
            "below_min_vault_close",
            f"vault close settled_sompi ({settled}) is below the 0.41 KAS ({MIN_VAULT_CLOSE_SOMPI} sompi) minimum",
        )
    if settled > cap:
        raise CovenantStateError("over_capacity", f"settled_sompi ({settled}) exceeds vault capacity ({cap})")
    fee = covenant_fee(settled)
    seller_out = settled - fee
    if seller_out < MIN_OUT_SOMPI:
        raise CovenantStateError("below_min_out", f"seller payout ({seller_out}) is below MIN_OUT ({MIN_OUT_SOMPI})")
    remainder = cap - settled
    if remainder - miner_allow >= MIN_OUT_SOMPI:
        buyer_change = remainder - miner_allow
        miner_fee = miner_allow
    else:
        buyer_change = 0
        miner_fee = remainder
    return SettlementFigures(
        settled_sompi=settled,
        seller_sompi=seller_out,
        treasury_fee_sompi=fee,
        buyer_change_sompi=buyer_change,
        miner_fee_sompi=miner_fee,
    )


# --------------------------------------------------------------------------------------------------------------------
# Models & UTXO probe protocol
# --------------------------------------------------------------------------------------------------------------------


class VaultUtxoStatus(BaseModel):
    """Live L1 UTXO and DAA status returned by a VaultUtxoProbe."""

    model_config = _STRICT

    unspent: StrictBool
    utxo_sompi: NonNegativeInt
    current_daa: NonNegativeInt
    covenant_id: StrictStr

    @field_validator("covenant_id")
    @classmethod
    def _cov_id(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value) or value == ZERO_COVENANT_ID:
            raise ValueError("covenant_id must be 64 lowercase non-zero hex characters")
        return value


@runtime_checkable
class VaultUtxoProbe(Protocol):
    """Read-only L1 probe checking whether a covenant vault UTXO is unspent and returning the current DAA score."""

    async def inspect_utxo(self, utxo_txid: str, utxo_vout: int, covenant_id: str) -> VaultUtxoStatus: ...


class VaultOpenRequest(BaseModel):
    """Register a user-funded non-custodial Streaming Micro-Call Vault UTXO with GateKeeper."""

    model_config = _STRICT

    vault_id: StrictStr
    covenant_id: StrictStr
    network: StrictStr = COVENANT_NETWORK
    utxo_txid: StrictStr
    utxo_vout: NonNegativeInt
    buyer_pubkey: StrictStr
    seller_pubkey: StrictStr
    capacity_sompi: PositiveSompi
    expiry_daa: PositiveSompi
    close_buffer_daa: NonNegativeInt = DEFAULT_CLOSE_BUFFER_DAA
    max_miner_fee_sompi: NonNegativeInt = MAX_MINER_FEE_SOMPI
    session_cap_sompi: PositiveSompi | None = None

    @field_validator("vault_id")
    @classmethod
    def _vid(cls, value: str) -> str:
        if not _VAULT_ID_RE.fullmatch(value):
            raise ValueError("vault_id must be 1..128 alphanumeric/._- characters")
        return value

    @field_validator("covenant_id")
    @classmethod
    def _cid(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value) or value == ZERO_COVENANT_ID:
            raise ValueError("covenant_id must be 64 lowercase non-zero hex characters")
        return value

    @field_validator("utxo_txid")
    @classmethod
    def _txid(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("utxo_txid must be 64 lowercase hex characters")
        return value

    @field_validator("buyer_pubkey", "seller_pubkey")
    @classmethod
    def _pk(cls, value: str) -> str:
        if not is_valid_xonly_pubkey(value):
            raise ValueError("public key must be a valid 32-byte BIP-340 x-only key")
        return value


class StreamingVaultRecord(BaseModel):
    """Public non-custodial state of a registered Streaming Micro-Call Vault (zero private keys)."""

    model_config = _STRICT

    vault_id: StrictStr
    covenant_id: StrictStr
    network: StrictStr
    utxo_txid: StrictStr
    utxo_vout: NonNegativeInt
    buyer_pubkey: StrictStr
    seller_pubkey: StrictStr
    capacity_sompi: PositiveSompi
    expiry_daa: PositiveSompi
    close_buffer_daa: NonNegativeInt
    max_miner_fee_sompi: NonNegativeInt
    session_cap_sompi: PositiveSompi | None = None
    status: VaultStatus = "open"
    sequence: NonNegativeInt = 0
    cumulative_settled_sompi: NonNegativeInt = 0
    last_response_sha256: StrictStr | None = None
    last_voucher_sig: StrictStr | None = None
    last_batch_voucher_sig: StrictStr | None = None

    @property
    def remaining_sompi(self) -> int:
        return max(0, self.capacity_sompi - self.cumulative_settled_sompi)

    @property
    def close_cutoff_daa(self) -> int:
        return self.expiry_daa - self.close_buffer_daa


class StreamingVoucherProof(BaseModel):
    """Cumulative state signed by the buyer for one off-chain streaming vault call."""

    model_config = _STRICT

    covenant_id: StrictStr
    sequence: Annotated[StrictInt, Field(ge=1)]
    cumulative_settled_sompi: PositiveSompi
    response_sha256: StrictStr
    buyer_sig: StrictStr
    batch_voucher_sig: StrictStr | None = None

    @field_validator("covenant_id")
    @classmethod
    def _cid(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value) or value == ZERO_COVENANT_ID:
            raise ValueError("covenant_id must be 64 lowercase non-zero hex characters")
        return value

    @field_validator("response_sha256")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("response_sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("buyer_sig")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("buyer_sig must be 128 lowercase hex characters")
        return value

    @field_validator("batch_voucher_sig")
    @classmethod
    def _bsig(cls, value: str | None) -> str | None:
        if value is not None and not _HEX128_RE.fullmatch(value):
            raise ValueError("batch_voucher_sig must be 128 lowercase hex characters")
        return value


class CoopCloseRequest(BaseModel):
    """Cooperative close signed by both buyer and seller."""

    model_config = _STRICT

    final_sequence: NonNegativeInt
    settled_sompi: PositiveSompi
    buyer_sig: StrictStr
    seller_sig: StrictStr

    @field_validator("buyer_sig", "seller_sig")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("signature must be 128 lowercase hex characters")
        return value


class BatchCloseRequest(BaseModel):
    """Unilateral seller close before the close cut-off using the buyer's highest signed batch voucher."""

    model_config = _STRICT

    sequence: Annotated[StrictInt, Field(ge=1)]
    batch_calls: Annotated[StrictInt, Field(ge=1)]
    settled_sompi: PositiveSompi
    buyer_batch_sig: StrictStr
    seller_sig: StrictStr

    @field_validator("buyer_batch_sig", "seller_sig")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("signature must be 128 lowercase hex characters")
        return value


class RefundRequest(BaseModel):
    """Buyer timeout refund after current_daa >= vault.expiry_daa."""

    model_config = _STRICT

    buyer_sig: StrictStr

    @field_validator("buyer_sig")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("buyer_sig must be 128 lowercase hex characters")
        return value


class CloseSettlementResult(BaseModel):
    """Outcome of a cooperative close, unilateral batch close, or buyer timeout refund."""

    model_config = _STRICT

    vault_id: StrictStr
    covenant_id: StrictStr
    close_path: Literal["coop_close", "batch_close", "refund"]
    status: VaultStatus
    final_sequence: NonNegativeInt
    settled_sompi: NonNegativeInt
    seller_sompi: NonNegativeInt
    treasury_fee_sompi: NonNegativeInt
    buyer_change_sompi: NonNegativeInt
    miner_fee_sompi: NonNegativeInt


class ComputeVoucherDelegation(BaseModel):
    """Holder-signed delegation tying a transferable compute voucher to a scoped agent key within expiry."""

    model_config = _STRICT

    covenant_id: StrictStr
    utxo_txid: StrictStr
    utxo_vout: NonNegativeInt
    holder_pubkey: StrictStr
    agent_pubkey: StrictStr
    max_amount_sompi: PositiveSompi
    expiry_daa: PositiveSompi
    close_buffer_daa: NonNegativeInt = DEFAULT_CLOSE_BUFFER_DAA
    scope_sha256: StrictStr
    holder_sig: StrictStr
    network: StrictStr = COVENANT_NETWORK

    @field_validator("covenant_id")
    @classmethod
    def _cid(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value) or value == ZERO_COVENANT_ID:
            raise ValueError("covenant_id must be 64 lowercase non-zero hex characters")
        return value

    @field_validator("utxo_txid", "scope_sha256")
    @classmethod
    def _h64(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("field must be 64 lowercase hex characters")
        return value

    @field_validator("holder_pubkey", "agent_pubkey")
    @classmethod
    def _pk(cls, value: str) -> str:
        if not is_valid_xonly_pubkey(value):
            raise ValueError("public key must be a valid 32-byte BIP-340 x-only key")
        return value

    @field_validator("holder_sig")
    @classmethod
    def _hsig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("holder_sig must be 128 lowercase hex characters")
        return value


class ComputeVoucherProof(BaseModel):
    """Agent-signed redemption of a delegated compute-credit voucher bound to a delivered response."""

    model_config = _STRICT

    delegation: ComputeVoucherDelegation
    seller_pubkey: StrictStr
    amount_sompi: PositiveSompi
    response_sha256: StrictStr
    agent_sig: StrictStr

    @field_validator("seller_pubkey")
    @classmethod
    def _pk(cls, value: str) -> str:
        if not is_valid_xonly_pubkey(value):
            raise ValueError("seller_pubkey must be a valid 32-byte BIP-340 x-only key")
        return value

    @field_validator("response_sha256")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("response_sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("agent_sig")
    @classmethod
    def _asig(cls, value: str) -> str:
        if not _HEX128_RE.fullmatch(value):
            raise ValueError("agent_sig must be 128 lowercase hex characters")
        return value


class PreflightResult(BaseModel):
    """Result of a successful fail-closed vault pre-flight check."""

    model_config = _STRICT

    vault_id: StrictStr
    covenant_id: StrictStr
    current_daa: NonNegativeInt
    close_cutoff_daa: NonNegativeInt
    remaining_sompi: NonNegativeInt
    next_sequence: Annotated[StrictInt, Field(ge=1)]


class CovenantMetricsSnapshot(BaseModel):
    """Covenant health metrics exposed by GateKeeper."""

    model_config = _STRICT

    network: StrictStr = COVENANT_NETWORK
    open_vaults: NonNegativeInt
    accepted_vouchers: NonNegativeInt
    cooperative_closes: NonNegativeInt
    batch_closes: NonNegativeInt
    refunds: NonNegativeInt
    failed_preflight_checks: NonNegativeInt
    total_settled_sompi: NonNegativeInt


@dataclass
class _MutableMetrics:
    open_vaults: int = 0
    accepted_vouchers: int = 0
    cooperative_closes: int = 0
    batch_closes: int = 0
    refunds: int = 0
    failed_preflight_checks: int = 0
    total_settled_sompi: int = 0


# --------------------------------------------------------------------------------------------------------------------
# CovenantVaultManager: non-custodial, fail-closed, per-vault asyncio.Lock serialized
# --------------------------------------------------------------------------------------------------------------------


class CovenantVaultManager:
    """Manages non-custodial Streaming Micro-Call Vaults and Compute-Credit Vouchers for GateKeeper."""

    def __init__(self, utxo_probe: VaultUtxoProbe) -> None:
        if not isinstance(utxo_probe, VaultUtxoProbe):
            raise TypeError("utxo_probe must implement VaultUtxoProbe")
        self._probe = utxo_probe
        self._vaults: dict[str, StreamingVaultRecord] = {}
        self._vault_locks: dict[str, asyncio.Lock] = {}
        self._voucher_locks: dict[str, asyncio.Lock] = {}
        self._redeemed_vouchers: set[str] = set()
        self._metrics = _MutableMetrics()

    def _lock_for_vault(self, vault_id: str) -> asyncio.Lock:
        lock = self._vault_locks.get(vault_id)
        if lock is None:
            lock = asyncio.Lock()
            self._vault_locks[vault_id] = lock
        return lock

    def _lock_for_voucher(self, covenant_id: str) -> asyncio.Lock:
        lock = self._voucher_locks.get(covenant_id)
        if lock is None:
            lock = asyncio.Lock()
            self._voucher_locks[covenant_id] = lock
        return lock

    def open_vault(self, req: VaultOpenRequest) -> StreamingVaultRecord:
        """Register a funded non-custodial Streaming Micro-Call Vault."""
        if req.network != COVENANT_NETWORK:
            raise CovenantError("wrong_network", f"only {COVENANT_NETWORK} is supported for covenants")
        if req.vault_id in self._vaults:
            raise CovenantStateError("vault_exists", f"vault {req.vault_id!r} is already registered")
        # Uniqueness across all vaults (open or finalized): a second vault_id may never alias the same
        # covenant_id or the same funding outpoint (utxo_txid, utxo_vout). Otherwise it would start at
        # sequence 0 and could replay an already-accepted signed voucher against the same L1 UTXO.
        norm_cov = req.covenant_id.lower()
        norm_outpoint = (req.utxo_txid.lower(), req.utxo_vout)
        for existing in self._vaults.values():
            if existing.covenant_id.lower() == norm_cov:
                raise CovenantStateError(
                    "duplicate_covenant_id",
                    f"covenant_id is already registered to vault {existing.vault_id!r}",
                )
            if (existing.utxo_txid.lower(), existing.utxo_vout) == norm_outpoint:
                raise CovenantStateError(
                    "duplicate_vault_utxo",
                    f"vault UTXO outpoint is already registered to vault {existing.vault_id!r}",
                )
        if req.buyer_pubkey == req.seller_pubkey:
            raise CovenantError("same_party", "buyer_pubkey and seller_pubkey must differ")
        if req.capacity_sompi < MIN_VAULT_CLOSE_SOMPI:
            raise CovenantError(
                "below_min_vault_close",
                f"vault capacity ({req.capacity_sompi}) must be at least 0.41 KAS ({MIN_VAULT_CLOSE_SOMPI} sompi)",
            )
        if req.capacity_sompi > MAX_FEE_BASE_SOMPI:
            raise CovenantError("out_of_range", "vault capacity exceeds MAX_FEE_BASE_SOMPI")
        if req.expiry_daa <= req.close_buffer_daa:
            raise CovenantError("invalid_expiry", "expiry_daa must be greater than close_buffer_daa")
        if req.max_miner_fee_sompi >= req.capacity_sompi:
            raise CovenantError("invalid_miner_fee", "max_miner_fee_sompi must be less than capacity_sompi")

        record = StreamingVaultRecord(
            vault_id=req.vault_id,
            covenant_id=req.covenant_id,
            network=req.network,
            utxo_txid=req.utxo_txid,
            utxo_vout=req.utxo_vout,
            buyer_pubkey=req.buyer_pubkey,
            seller_pubkey=req.seller_pubkey,
            capacity_sompi=req.capacity_sompi,
            expiry_daa=req.expiry_daa,
            close_buffer_daa=req.close_buffer_daa,
            max_miner_fee_sompi=req.max_miner_fee_sompi,
            session_cap_sompi=req.session_cap_sompi,
        )
        self._vaults[record.vault_id] = record
        self._lock_for_vault(record.vault_id)
        self._metrics.open_vaults += 1
        return record

    def get_vault(self, vault_id: str) -> StreamingVaultRecord:
        record = self._vaults.get(vault_id)
        if record is None:
            raise CovenantStateError("vault_not_found", f"unknown vault {vault_id!r}")
        return record

    def list_vaults(self) -> list[StreamingVaultRecord]:
        return list(self._vaults.values())

    def metrics(self) -> CovenantMetricsSnapshot:
        return CovenantMetricsSnapshot(
            network=COVENANT_NETWORK,
            open_vaults=self._metrics.open_vaults,
            accepted_vouchers=self._metrics.accepted_vouchers,
            cooperative_closes=self._metrics.cooperative_closes,
            batch_closes=self._metrics.batch_closes,
            refunds=self._metrics.refunds,
            failed_preflight_checks=self._metrics.failed_preflight_checks,
            total_settled_sompi=self._metrics.total_settled_sompi,
        )

    def metrics_prometheus(self) -> str:
        snap = self.metrics()
        lines = [
            "# HELP gatekeeper_covenant_open_vaults Currently open streaming vaults",
            "# TYPE gatekeeper_covenant_open_vaults gauge",
            f"gatekeeper_covenant_open_vaults {snap.open_vaults}",
            "# HELP gatekeeper_covenant_accepted_vouchers Total accepted covenant vouchers",
            "# TYPE gatekeeper_covenant_accepted_vouchers counter",
            f"gatekeeper_covenant_accepted_vouchers {snap.accepted_vouchers}",
            "# HELP gatekeeper_covenant_cooperative_closes Total cooperative vault closes",
            "# TYPE gatekeeper_covenant_cooperative_closes counter",
            f"gatekeeper_covenant_cooperative_closes {snap.cooperative_closes}",
            "# HELP gatekeeper_covenant_batch_closes Total unilateral seller batch closes",
            "# TYPE gatekeeper_covenant_batch_closes counter",
            f"gatekeeper_covenant_batch_closes {snap.batch_closes}",
            "# HELP gatekeeper_covenant_refunds Total buyer timeout refunds",
            "# TYPE gatekeeper_covenant_refunds counter",
            f"gatekeeper_covenant_refunds {snap.refunds}",
            "# HELP gatekeeper_covenant_failed_preflight_checks Total failed covenant pre-flight checks",
            "# TYPE gatekeeper_covenant_failed_preflight_checks counter",
            f"gatekeeper_covenant_failed_preflight_checks {snap.failed_preflight_checks}",
            "# HELP gatekeeper_covenant_total_settled_sompi Cumulative sompi settled via covenant vouchers",
            "# TYPE gatekeeper_covenant_total_settled_sompi counter",
            f"gatekeeper_covenant_total_settled_sompi {snap.total_settled_sompi}",
        ]
        return "\n".join(lines) + "\n"

    async def _probe_utxo_fail_closed(self, utxo_txid: str, utxo_vout: int, covenant_id: str) -> VaultUtxoStatus:
        try:
            raw = await self._probe.inspect_utxo(utxo_txid, utxo_vout, covenant_id)
        except Exception as exc:
            raise CovenantPreflightError("rpc_unavailable", f"UTXO probe failed: {type(exc).__name__}") from exc
        if not isinstance(raw, VaultUtxoStatus):
            raise CovenantPreflightError("rpc_invalid_response", "UTXO probe returned an invalid status object")
        return raw

    def _fail_preflight(self, code: str, message: str) -> CovenantPreflightError:
        self._metrics.failed_preflight_checks += 1
        return CovenantPreflightError(code, message)

    async def _preflight_unlocked(
        self,
        vault_id: str,
        *,
        price_sompi: int,
        per_call_cap_sompi: int,
        session_cap_sompi: int | None = None,
        expected_covenant_id: str | None = None,
        expected_seller_pubkey: str | None = None,
    ) -> PreflightResult:
        try:
            price = _require_strict_int(price_sompi, "price_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
            per_call_cap = _require_strict_int(
                per_call_cap_sompi, "per_call_cap_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI
            )
            sess_cap = (
                _require_strict_int(session_cap_sompi, "session_cap_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI)
                if session_cap_sompi is not None
                else None
            )
        except CovenantError as exc:
            raise self._fail_preflight(exc.code, exc.message) from exc

        vault = self._vaults.get(vault_id)
        if vault is None:
            raise self._fail_preflight("vault_not_found", f"unknown vault {vault_id!r}")
        if vault.status != "open":
            raise self._fail_preflight("vault_not_open", f"vault {vault_id!r} is {vault.status}")
        if vault.network != COVENANT_NETWORK:
            raise self._fail_preflight("wrong_network", f"vault network {vault.network!r} is not {COVENANT_NETWORK}")
        if expected_covenant_id is not None and expected_covenant_id != vault.covenant_id:
            raise self._fail_preflight("covenant_id_mismatch", "expected covenant_id does not match vault")
        if expected_seller_pubkey is not None and expected_seller_pubkey != vault.seller_pubkey:
            raise self._fail_preflight("seller_mismatch", "expected seller_pubkey does not match vault")
        if price > per_call_cap:
            raise self._fail_preflight("over_per_call_cap", f"price {price} exceeds per-call cap {per_call_cap}")

        effective_session_cap = vault.session_cap_sompi
        if sess_cap is not None:
            effective_session_cap = (
                min(effective_session_cap, sess_cap) if effective_session_cap is not None else sess_cap
            )
        if effective_session_cap is not None and vault.cumulative_settled_sompi + price > effective_session_cap:
            raise self._fail_preflight(
                "over_session_cap",
                f"cumulative {vault.cumulative_settled_sompi + price} exceeds session cap {effective_session_cap}",
            )
        if price > vault.remaining_sompi:
            raise self._fail_preflight(
                "insufficient_allowance",
                f"price {price} exceeds vault remaining allowance {vault.remaining_sompi}",
            )

        try:
            utxo = await self._probe_utxo_fail_closed(vault.utxo_txid, vault.utxo_vout, vault.covenant_id)
        except CovenantPreflightError:
            self._metrics.failed_preflight_checks += 1
            raise

        if not utxo.unspent:
            raise self._fail_preflight("vault_utxo_spent", f"vault {vault_id!r} L1 UTXO is already spent")
        if utxo.covenant_id != vault.covenant_id:
            raise self._fail_preflight("covenant_id_mismatch", "on-chain UTXO covenant_id does not match vault")
        if utxo.utxo_sompi < vault.capacity_sompi:
            raise self._fail_preflight(
                "utxo_underfunded",
                f"on-chain UTXO value {utxo.utxo_sompi} is below vault capacity {vault.capacity_sompi}",
            )
        if utxo.current_daa >= vault.close_cutoff_daa:
            raise self._fail_preflight(
                "past_close_cutoff",
                f"current DAA {utxo.current_daa} reached close cut-off {vault.close_cutoff_daa}",
            )

        return PreflightResult(
            vault_id=vault.vault_id,
            covenant_id=vault.covenant_id,
            current_daa=utxo.current_daa,
            close_cutoff_daa=vault.close_cutoff_daa,
            remaining_sompi=vault.remaining_sompi,
            next_sequence=vault.sequence + 1,
        )

    async def preflight_vault(
        self,
        vault_id: str,
        *,
        price_sompi: int,
        per_call_cap_sompi: int,
        session_cap_sompi: int | None = None,
        expected_covenant_id: str | None = None,
        expected_seller_pubkey: str | None = None,
    ) -> PreflightResult:
        """Fail-closed vault pre-flight check before signing or accepting any voucher."""
        async with self._lock_for_vault(vault_id):
            return await self._preflight_unlocked(
                vault_id,
                price_sompi=price_sompi,
                per_call_cap_sompi=per_call_cap_sompi,
                session_cap_sompi=session_cap_sompi,
                expected_covenant_id=expected_covenant_id,
                expected_seller_pubkey=expected_seller_pubkey,
            )

    async def accept_streaming_voucher(
        self,
        vault_id: str,
        voucher: StreamingVoucherProof,
        *,
        price_sompi: int,
        expected_response_sha256: str,
        per_call_cap_sompi: int,
        session_cap_sompi: int | None = None,
    ) -> StreamingVaultRecord:
        """Verify and commit one cumulative off-chain streaming voucher under the per-vault lock."""
        async with self._lock_for_vault(vault_id):
            await self._preflight_unlocked(
                vault_id,
                price_sompi=price_sompi,
                per_call_cap_sompi=per_call_cap_sompi,
                session_cap_sompi=session_cap_sompi,
                expected_covenant_id=voucher.covenant_id,
            )
            vault = self._vaults[vault_id]

            if voucher.sequence <= vault.sequence:
                raise CovenantStateError(
                    "replayed_state",
                    f"sequence {voucher.sequence} was already accepted (current sequence {vault.sequence})",
                )
            if voucher.sequence != vault.sequence + 1:
                raise CovenantStateError(
                    "out_of_order_state",
                    f"expected sequence {vault.sequence + 1}, got {voucher.sequence}",
                )

            expected_cumulative = vault.cumulative_settled_sompi + price_sompi
            if voucher.cumulative_settled_sompi != expected_cumulative:
                raise CovenantStateError(
                    "cumulative_mismatch",
                    f"expected cumulative_settled_sompi {expected_cumulative}, got {voucher.cumulative_settled_sompi}",
                )

            if not _HEX64_RE.fullmatch(expected_response_sha256):
                raise CovenantStateError("bad_response_sha256", "expected_response_sha256 must be 64 lowercase hex")
            if voucher.response_sha256 != expected_response_sha256:
                raise CovenantStateError(
                    "response_hash_mismatch",
                    "voucher response_sha256 does not match the delivered response body",
                )

            digest = streaming_state_digest(
                vault.covenant_id,
                voucher.sequence,
                voucher.cumulative_settled_sompi,
                voucher.response_sha256,
                network=vault.network,
            )
            if not verify_schnorr(digest, bytes.fromhex(vault.buyer_pubkey), bytes.fromhex(voucher.buyer_sig)):
                raise CovenantStateError(
                    "bad_signature", "buyer BIP-340 Schnorr signature on streaming state is invalid"
                )

            if voucher.batch_voucher_sig is not None:
                b_digest = batch_voucher_digest(
                    vault.covenant_id,
                    voucher.sequence,
                    voucher.sequence,
                    voucher.cumulative_settled_sompi,
                    network=vault.network,
                )
                if not verify_schnorr(
                    b_digest, bytes.fromhex(vault.buyer_pubkey), bytes.fromhex(voucher.batch_voucher_sig)
                ):
                    raise CovenantStateError("bad_signature", "buyer BIP-340 signature on batch voucher is invalid")

            updated = vault.model_copy(
                update={
                    "sequence": voucher.sequence,
                    "cumulative_settled_sompi": voucher.cumulative_settled_sompi,
                    "last_response_sha256": voucher.response_sha256,
                    "last_voucher_sig": voucher.buyer_sig,
                    "last_batch_voucher_sig": voucher.batch_voucher_sig or vault.last_batch_voucher_sig,
                }
            )
            self._vaults[vault_id] = updated
            self._metrics.accepted_vouchers += 1
            self._metrics.total_settled_sompi += price_sompi
            return updated

    async def coop_close(self, vault_id: str, req: CoopCloseRequest) -> CloseSettlementResult:
        """Execute cooperative close (both buyer and seller sign; enforces 0.41 KAS min close)."""
        async with self._lock_for_vault(vault_id):
            vault = self.get_vault(vault_id)
            if vault.status != "open":
                raise CovenantStateError("vault_not_open", f"vault {vault_id!r} is already {vault.status}")
            utxo = await self._probe_utxo_fail_closed(vault.utxo_txid, vault.utxo_vout, vault.covenant_id)
            if not utxo.unspent:
                raise CovenantStateError("vault_utxo_spent", f"vault {vault_id!r} L1 UTXO is already spent")
            if utxo.covenant_id.lower() != vault.covenant_id.lower():
                raise CovenantStateError("covenant_id_mismatch", "on-chain UTXO covenant_id does not match vault")
            if req.final_sequence < vault.sequence:
                raise CovenantStateError(
                    "stale_sequence",
                    f"final_sequence {req.final_sequence} is below accepted sequence {vault.sequence}",
                )
            if req.settled_sompi < vault.cumulative_settled_sompi:
                raise CovenantStateError(
                    "settled_decreased",
                    f"settled_sompi {req.settled_sompi} is below accepted cumulative {vault.cumulative_settled_sompi}",
                )
            figures = covenant_settlement_figures(
                vault.capacity_sompi, req.settled_sompi, max_miner_fee_sompi=vault.max_miner_fee_sompi
            )
            digest = coop_close_digest(vault.covenant_id, req.final_sequence, req.settled_sompi, network=vault.network)
            if not verify_schnorr(digest, bytes.fromhex(vault.buyer_pubkey), bytes.fromhex(req.buyer_sig)):
                raise CovenantStateError("bad_signature", "buyer cooperative close signature is invalid")
            if not verify_schnorr(digest, bytes.fromhex(vault.seller_pubkey), bytes.fromhex(req.seller_sig)):
                raise CovenantStateError("bad_signature", "seller cooperative close signature is invalid")

            self._vaults[vault_id] = vault.model_copy(
                update={
                    "status": "closed_coop",
                    "sequence": req.final_sequence,
                    "cumulative_settled_sompi": req.settled_sompi,
                }
            )
            self._metrics.open_vaults = max(0, self._metrics.open_vaults - 1)
            self._metrics.cooperative_closes += 1
            return CloseSettlementResult(
                vault_id=vault.vault_id,
                covenant_id=vault.covenant_id,
                close_path="coop_close",
                status="closed_coop",
                final_sequence=req.final_sequence,
                settled_sompi=figures.settled_sompi,
                seller_sompi=figures.seller_sompi,
                treasury_fee_sompi=figures.treasury_fee_sompi,
                buyer_change_sompi=figures.buyer_change_sompi,
                miner_fee_sompi=figures.miner_fee_sompi,
            )

    async def batch_close(self, vault_id: str, req: BatchCloseRequest) -> CloseSettlementResult:
        """Unilateral seller close before the close cut-off using buyer's highest signed batch voucher."""
        async with self._lock_for_vault(vault_id):
            vault = self.get_vault(vault_id)
            if vault.status != "open":
                raise CovenantStateError("vault_not_open", f"vault {vault_id!r} is already {vault.status}")
            utxo = await self._probe_utxo_fail_closed(vault.utxo_txid, vault.utxo_vout, vault.covenant_id)
            if not utxo.unspent:
                raise CovenantStateError("vault_utxo_spent", f"vault {vault_id!r} L1 UTXO is already spent")
            if utxo.covenant_id != vault.covenant_id:
                raise CovenantStateError("covenant_id_mismatch", "on-chain UTXO covenant_id does not match vault")
            if utxo.current_daa >= vault.close_cutoff_daa:
                raise CovenantStateError(
                    "past_close_cutoff",
                    f"batch_close rejected at DAA {utxo.current_daa} >= cut-off {vault.close_cutoff_daa}",
                )
            if req.sequence < vault.sequence:
                raise CovenantStateError(
                    "stale_sequence",
                    f"batch_close sequence {req.sequence} is below accepted sequence {vault.sequence}",
                )
            if req.settled_sompi < vault.cumulative_settled_sompi:
                raise CovenantStateError(
                    "settled_decreased",
                    f"settled_sompi {req.settled_sompi} is below accepted cumulative {vault.cumulative_settled_sompi}",
                )
            figures = covenant_settlement_figures(
                vault.capacity_sompi, req.settled_sompi, max_miner_fee_sompi=vault.max_miner_fee_sompi
            )
            digest = batch_voucher_digest(
                vault.covenant_id, req.sequence, req.batch_calls, req.settled_sompi, network=vault.network
            )
            if not verify_schnorr(digest, bytes.fromhex(vault.buyer_pubkey), bytes.fromhex(req.buyer_batch_sig)):
                raise CovenantStateError("bad_signature", "buyer batch voucher signature is invalid")
            if not verify_schnorr(digest, bytes.fromhex(vault.seller_pubkey), bytes.fromhex(req.seller_sig)):
                raise CovenantStateError("bad_signature", "seller batch_close signature is invalid")

            self._vaults[vault_id] = vault.model_copy(
                update={
                    "status": "closed_batch",
                    "sequence": req.sequence,
                    "cumulative_settled_sompi": req.settled_sompi,
                }
            )
            self._metrics.open_vaults = max(0, self._metrics.open_vaults - 1)
            self._metrics.batch_closes += 1
            return CloseSettlementResult(
                vault_id=vault.vault_id,
                covenant_id=vault.covenant_id,
                close_path="batch_close",
                status="closed_batch",
                final_sequence=req.sequence,
                settled_sompi=figures.settled_sompi,
                seller_sompi=figures.seller_sompi,
                treasury_fee_sompi=figures.treasury_fee_sompi,
                buyer_change_sompi=figures.buyer_change_sompi,
                miner_fee_sompi=figures.miner_fee_sompi,
            )

    async def refund(self, vault_id: str, req: RefundRequest) -> CloseSettlementResult:
        """Buyer timeout refund strictly after current_daa >= vault.expiry_daa."""
        async with self._lock_for_vault(vault_id):
            vault = self.get_vault(vault_id)
            if vault.status != "open":
                raise CovenantStateError("vault_not_open", f"vault {vault_id!r} is already {vault.status}")
            utxo = await self._probe_utxo_fail_closed(vault.utxo_txid, vault.utxo_vout, vault.covenant_id)
            if not utxo.unspent:
                raise CovenantStateError("vault_utxo_spent", f"vault {vault_id!r} L1 UTXO is already spent")
            if utxo.covenant_id != vault.covenant_id:
                raise CovenantStateError("covenant_id_mismatch", "on-chain UTXO covenant_id does not match vault")
            if utxo.current_daa < vault.expiry_daa:
                raise CovenantStateError(
                    "vault_not_expired",
                    f"refund unavailable before expiry_daa {vault.expiry_daa} (current DAA {utxo.current_daa})",
                )
            refund_sompi = vault.capacity_sompi - vault.max_miner_fee_sompi
            if refund_sompi < MIN_OUT_SOMPI:
                raise CovenantStateError("below_min_out", "refund output is below MIN_OUT")
            digest = refund_digest(vault.covenant_id, refund_sompi, network=vault.network)
            if not verify_schnorr(digest, bytes.fromhex(vault.buyer_pubkey), bytes.fromhex(req.buyer_sig)):
                raise CovenantStateError("bad_signature", "buyer refund signature is invalid")

            self._vaults[vault_id] = vault.model_copy(update={"status": "refunded"})
            self._metrics.open_vaults = max(0, self._metrics.open_vaults - 1)
            self._metrics.refunds += 1
            return CloseSettlementResult(
                vault_id=vault.vault_id,
                covenant_id=vault.covenant_id,
                close_path="refund",
                status="refunded",
                final_sequence=vault.sequence,
                settled_sompi=0,
                seller_sompi=0,
                treasury_fee_sompi=0,
                buyer_change_sompi=refund_sompi,
                miner_fee_sompi=vault.max_miner_fee_sompi,
            )

    async def redeem_compute_voucher(
        self,
        proof: ComputeVoucherProof,
        *,
        expected_response_sha256: str,
        expected_scope_sha256: str,
        per_call_cap_sompi: int,
    ) -> SettlementFigures:
        """Verify and redeem a single-spend transferable compute-credit voucher tied to a scoped agent key."""
        delegation = proof.delegation
        async with self._lock_for_voucher(delegation.covenant_id):
            if delegation.covenant_id in self._redeemed_vouchers:
                raise CovenantStateError("voucher_already_redeemed", "compute voucher has already been redeemed")
            if delegation.network != COVENANT_NETWORK:
                raise self._fail_preflight("wrong_network", f"only {COVENANT_NETWORK} is supported for covenants")
            try:
                cap = _require_strict_int(
                    per_call_cap_sompi, "per_call_cap_sompi", minimum=1, maximum=MAX_FEE_BASE_SOMPI
                )
            except CovenantError as exc:
                raise self._fail_preflight(exc.code, exc.message) from exc
            if proof.amount_sompi > cap:
                raise self._fail_preflight("over_per_call_cap", "compute voucher amount exceeds per-call cap")
            if proof.amount_sompi > delegation.max_amount_sompi:
                raise self._fail_preflight("over_delegation_cap", "compute voucher amount exceeds delegation cap")
            if delegation.scope_sha256 != expected_scope_sha256:
                raise self._fail_preflight("scope_mismatch", "compute voucher agent scope does not match request")
            if proof.response_sha256 != expected_response_sha256:
                raise CovenantStateError("response_hash_mismatch", "compute voucher response_sha256 mismatch")

            try:
                utxo = await self._probe_utxo_fail_closed(
                    delegation.utxo_txid, delegation.utxo_vout, delegation.covenant_id
                )
            except CovenantPreflightError:
                self._metrics.failed_preflight_checks += 1
                raise

            if not utxo.unspent:
                raise self._fail_preflight("vault_utxo_spent", "compute voucher UTXO is already spent")
            if utxo.covenant_id != delegation.covenant_id:
                raise self._fail_preflight("covenant_id_mismatch", "on-chain UTXO covenant_id mismatch")
            if utxo.utxo_sompi < proof.amount_sompi:
                raise self._fail_preflight("insufficient_allowance", "compute voucher UTXO is underfunded")
            cutoff = delegation.expiry_daa - delegation.close_buffer_daa
            if utxo.current_daa >= cutoff:
                raise self._fail_preflight(
                    "past_close_cutoff",
                    f"compute voucher DAA {utxo.current_daa} reached expiry cut-off {cutoff}",
                )

            del_digest = compute_delegation_digest(
                delegation.covenant_id,
                delegation.agent_pubkey,
                delegation.max_amount_sompi,
                delegation.expiry_daa,
                delegation.scope_sha256,
                network=delegation.network,
            )
            if not verify_schnorr(
                del_digest, bytes.fromhex(delegation.holder_pubkey), bytes.fromhex(delegation.holder_sig)
            ):
                raise CovenantStateError("bad_signature", "holder delegation signature on compute voucher is invalid")

            red_digest = compute_voucher_digest(
                delegation.covenant_id,
                delegation.agent_pubkey,
                proof.seller_pubkey,
                proof.amount_sompi,
                delegation.expiry_daa,
                proof.response_sha256,
                network=delegation.network,
            )
            if not verify_schnorr(red_digest, bytes.fromhex(delegation.agent_pubkey), bytes.fromhex(proof.agent_sig)):
                raise CovenantStateError("bad_signature", "agent redemption signature on compute voucher is invalid")

            figures = (
                covenant_settlement_figures(
                    max(utxo.utxo_sompi, MIN_VAULT_CLOSE_SOMPI),
                    max(proof.amount_sompi, MIN_VAULT_CLOSE_SOMPI)
                    if proof.amount_sompi >= MIN_VAULT_CLOSE_SOMPI
                    else proof.amount_sompi,
                )
                if proof.amount_sompi >= MIN_VAULT_CLOSE_SOMPI
                else SettlementFigures(
                    settled_sompi=proof.amount_sompi,
                    seller_sompi=proof.amount_sompi,
                    treasury_fee_sompi=0,
                    buyer_change_sompi=max(0, utxo.utxo_sompi - proof.amount_sompi),
                    miner_fee_sompi=0,
                )
            )
            self._redeemed_vouchers.add(delegation.covenant_id)
            self._metrics.accepted_vouchers += 1
            self._metrics.total_settled_sompi += proof.amount_sompi
            return figures
