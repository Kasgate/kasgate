"""KasRelay node staking vault (`node_staking_vault.sil`): pinning, P2SH derivation, equivocation proofs.

TESTNET-10 ONLY (KCOS-17), non-custodial with zero admin keys. Equivocation digest (byte-identical on-chain):

    digest(payload) = SHA256(TH || TH || network(1) || cov_id(32) || epoch_hash(32) || payload(32))
    TH              = SHA256(b"KasGate-Node-Stake-Equivocation-v1")

Two valid `node_pubkey` signatures over different payloads for the same epoch let anyone route the whole stake to
`slash_spk` (one output, at least `stake - max_miner_fee`). The operator can `unbond` after `unbond_age_daa`.
"""

import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Final

from app.bip340 import sign_schnorr
from app.covenants._common import (
    DUMMY_SPK,
    MAX_MINER_FEE_SOMPI,
    MIN_OUT,
    NETWORK_BYTE,
    CovenantError,
    check_dispatch_tags,
    compile_bytecode,
    load_pinned_source,
    p2sh_address,
    p2sh_script_public_key,
    require_bytes,
    require_int,
    require_signature,
    require_tn10,
    require_xonly_pubkey,
    schnorr_ok,
    tagged_digest,
    tn10_p2pk_script_public_key,
)

SOURCE_PATH: Final = Path(__file__).with_name("node_staking_vault.sil")
SOURCE_SHA256: Final = "e1daf5d3932e617635501af24705e800cc5e4c84cf92c509dc910fafdda27b41"
SOURCE: Final = load_pinned_source(SOURCE_PATH, SOURCE_SHA256)
DISPATCH_TAGS: Final = MappingProxyType(
    {
        "slash": bytes.fromhex("1f7136c5"),
        "unbond": bytes.fromhex("cd116663"),
    }
)
EQUIVOCATION_TAG: Final = "KasGate-Node-Stake-Equivocation-v1"
EQUIVOCATION_TAG_HASH: Final = hashlib.sha256(EQUIVOCATION_TAG.encode("ascii")).digest()
MIN_STAKE_SOMPI: Final = 1_000_000_000
"""TN10-only test default: 10 KAS. Mainnet value reserved for Kyle."""
UNBOND_AGE_DAA: Final = 36_000
"""TN10-only test default: ~1h at 10 BPS. Mainnet value reserved for Kyle."""

check_dispatch_tags("node_staking_vault.sil", SOURCE, [bytes(32), DUMMY_SPK, NETWORK_BYTE, 1, 1, 1], DISPATCH_TAGS)


def tn10_slash_script_public_key(address: str) -> bytes:
    """Slash destination SPK: a `kaspatest:` P2PK Schnorr burn/treasury address (TN10 only)."""
    return tn10_p2pk_script_public_key(address)


@lru_cache(maxsize=1024)
def _redeem(node: bytes, slash_spk: bytes, network: bytes, min_stake: int, unbond_age: int, fee: int) -> bytes:
    return compile_bytecode(SOURCE, [node, slash_spk, network, min_stake, unbond_age, fee])


def _check_stake_params(min_stake_sompi: int, max_miner_fee: int) -> tuple[int, int]:
    fee = require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    min_stake = require_int("min_stake_sompi", min_stake_sompi, minimum=1)
    if min_stake - fee < MIN_OUT:
        raise CovenantError("below_min_out", "min_stake_sompi - max_miner_fee must be >= MIN_OUT (0.2 KAS)")
    return min_stake, fee


def redeem_script(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
) -> bytes:
    """Redeem script; order matches `NodeStakingVault(node_pubkey, slash_spk, network, min_stake, unbond_age, fee)`."""
    net = require_tn10(network)
    node = require_xonly_pubkey("node_pubkey", node_pubkey)
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    unbond_age = require_int("unbond_age_daa", unbond_age_daa, minimum=1)
    return _redeem(node, tn10_slash_script_public_key(slash_address), net, min_stake, unbond_age, fee)


def vault_script_public_key(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
) -> bytes:
    """P2SH script public key (u16 version || script) the stake output must carry."""
    redeem = redeem_script(
        node_pubkey,
        slash_address,
        min_stake_sompi=min_stake_sompi,
        unbond_age_daa=unbond_age_daa,
        max_miner_fee=max_miner_fee,
    )
    return p2sh_script_public_key(redeem)


def vault_address(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
) -> str:
    """`kaspatest:` P2SH address of the staking vault."""
    redeem = redeem_script(
        node_pubkey,
        slash_address,
        min_stake_sompi=min_stake_sompi,
        unbond_age_daa=unbond_age_daa,
        max_miner_fee=max_miner_fee,
    )
    return p2sh_address(redeem)


def equivocation_digest(network: object, covenant_id: bytes, epoch_hash: bytes, payload: bytes) -> bytes:
    """The exact 32-byte digest a node signs per (epoch, payload) and `slash` recomputes on-chain."""
    return tagged_digest(
        EQUIVOCATION_TAG_HASH,
        require_tn10(network),
        require_bytes("covenant_id", covenant_id, 32),
        require_bytes("epoch_hash", epoch_hash, 32),
        require_bytes("payload", payload, 32),
    )


def sign_epoch_payload(
    secret: bytes, *, network: object, covenant_id: bytes, epoch_hash: bytes, payload: bytes, aux: bytes = bytes(32)
) -> bytes:
    """BIP-340 signature of one epoch payload (node operator / tests helper; the gateway holds no node keys)."""
    return sign_schnorr(equivocation_digest(network, covenant_id, epoch_hash, payload), secret, aux)


@dataclass(frozen=True, slots=True)
class EquivocationProof:
    """A verified equivocation proof and the minimum slash output it entitles anyone to create."""

    covenant_id: bytes
    node_pubkey: bytes
    epoch_hash: bytes
    payload_a: bytes
    payload_b: bytes
    digest_a: bytes
    digest_b: bytes
    min_slash_output_sompi: int | None


def verify_equivocation_proof(
    *,
    network: object,
    covenant_id: bytes,
    node_pubkey: bytes,
    epoch_hash: bytes,
    payload_a: bytes,
    sig_a: bytes,
    payload_b: bytes,
    sig_b: bytes,
    stake_sompi: int | None = None,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
) -> EquivocationProof:
    """Check an equivocation proof exactly as `slash` would; raises `CovenantError` on any mismatch.

    Requires network 0x02, `payload_a != payload_b`, both Schnorr sigs valid under `node_pubkey` and, when
    `stake_sompi` is given, `stake >= min_stake_sompi` (an under-funded stake must never be listed).
    """
    net = require_tn10(network)
    cov = require_bytes("covenant_id", covenant_id, 32)
    node = require_xonly_pubkey("node_pubkey", node_pubkey)
    epoch = require_bytes("epoch_hash", epoch_hash, 32)
    pa = require_bytes("payload_a", payload_a, 32)
    pb = require_bytes("payload_b", payload_b, 32)
    sa = require_signature("sig_a", sig_a)
    sb = require_signature("sig_b", sig_b)
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    if pa == pb:
        raise CovenantError("same_payload", "payload_a and payload_b must differ to prove equivocation")
    min_out: int | None = None
    if stake_sompi is not None:
        stake = require_int("stake_sompi", stake_sompi, minimum=1)
        if stake < min_stake:
            raise CovenantError("under_staked", "stake is below min_stake_sompi")
        min_out = stake - fee
    digest_a = equivocation_digest(net, cov, epoch, pa)
    digest_b = equivocation_digest(net, cov, epoch, pb)
    if not schnorr_ok(digest_a, node, sa):
        raise CovenantError("bad_signature", "sig_a does not verify under node_pubkey")
    if not schnorr_ok(digest_b, node, sb):
        raise CovenantError("bad_signature", "sig_b does not verify under node_pubkey")
    return EquivocationProof(cov, node, epoch, pa, pb, digest_a, digest_b, min_out)


def unbond_allowed(*, utxo_age_daa: int, unbond_age_daa: int = UNBOND_AGE_DAA) -> bool:
    """Whether `unbond` is spendable: `this.ageDaa >= unbond_age_daa`."""
    age = require_int("utxo_age_daa", utxo_age_daa)
    return age >= require_int("unbond_age_daa", unbond_age_daa, minimum=1)
