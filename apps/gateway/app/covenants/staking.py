"""KasRelay node staking vault (`node_staking_vault.sil`): pinning, P2SH derivation, equivocation proofs.

Live on TESTNET-10 only (KCOS-17; mainnet 0x01 only with an explicit `mainnet_enabled=True`), non-custodial with
zero admin keys. Two-phase unbonding with SilverScript state
(`int state`: 0 = ACTIVE, 1 = UNBONDING):

- `initiate_unbond` (operator, ACTIVE only) re-locks the full stake (minus at most `max_miner_fee`, and never below
  `min_stake_sompi`) into the same template and covenant id with `state = 1`. The new UTXO restarts `this.ageDaa`.
- `complete_unbond` (operator, UNBONDING only) needs `this.ageDaa >= unbond_age_daa`.
- `slash` (anyone, ACTIVE or UNBONDING) needs two `node_pubkey` signatures over different payloads for one epoch:

    digest(payload) = SHA256(TH || TH || network(1) || cov_id(32) || epoch_hash(32) || payload(32))
    TH              = SHA256(b"KasGate-Node-Stake-Equivocation-v1")

  and routes the whole stake to `slash_spk` (one output, at least `max(min_stake, stake) - max_miner_fee`).

So the operator can never exit without a full `unbond_age_daa` window during which the stake stays slashable.
KasRelay node software must sign at most ONE payload per epoch; a second, different payload is slashable equivocation.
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
    network_for,
    network_script_public_key,
    p2pk_script_public_key,
    p2sh_address,
    p2sh_script_public_key,
    require_bytes,
    require_covenant_id,
    require_int,
    require_network,
    require_signature,
    require_xonly_pubkey,
    resolve_network,
    schnorr_ok,
    tagged_digest,
    tn10_script_public_key,
)

SOURCE_PATH: Final = Path(__file__).with_name("node_staking_vault.sil")
SOURCE_SHA256: Final = "50930588abf0d1dc9954075f43a34a3645fd2ac08af303a863e236cd67369f3a"
SOURCE: Final = load_pinned_source(SOURCE_PATH, SOURCE_SHA256)
DISPATCH_TAGS: Final = MappingProxyType(
    {
        "complete_unbond": bytes.fromhex("2f89f52f"),
        "initiate_unbond": bytes.fromhex("a7245ce3"),
        "slash": bytes.fromhex("1f7136c5"),
    }
)
EQUIVOCATION_TAG: Final = "KasGate-Node-Stake-Equivocation-v1"
EQUIVOCATION_TAG_HASH: Final = hashlib.sha256(EQUIVOCATION_TAG.encode("ascii")).digest()
STATE_ACTIVE: Final = 0
STATE_UNBONDING: Final = 1
MIN_STAKE_SOMPI: Final = 1_000_000_000
"""TN10-only test default: 10 KAS. Mainnet value reserved for mainnet launch."""
UNBOND_AGE_DAA: Final = 36_000
"""TN10-only test default: ~1h at 10 BPS. Mainnet value reserved for mainnet launch."""
MIN_STAKE_FUNDING_SOMPI: Final = MIN_STAKE_SOMPI + MAX_MINER_FEE_SOMPI
"""Recommended funding: `initiate_unbond` must keep `>= min_stake_sompi` after paying the miner fee."""

check_dispatch_tags(
    "node_staking_vault.sil", SOURCE, [bytes(32), DUMMY_SPK, NETWORK_BYTE, 1, 1, 1, STATE_ACTIVE], DISPATCH_TAGS
)


def validate_slash_spk(slash_spk: bytes, *, node_pubkey: bytes, canonical_treasury_spk: bytes | None = None) -> bytes:
    """Reject a slash destination the operator controls (`p2pk(node_pubkey)`) or, when given, anything but the canonical
    gateway treasury / burn SPK. Returns the serialized SPK (u16 version || script)."""
    spk = slash_spk
    if not isinstance(spk, bytes | bytearray) or len(spk) < 3 or bytes(spk[:2]) != b"\x00\x00":
        raise CovenantError("invalid_slash_spk", "slash_spk must be a version-0 serialized script public key")
    spk = bytes(spk)
    if spk == p2pk_script_public_key(require_xonly_pubkey("node_pubkey", node_pubkey)):
        raise CovenantError("self_slash_spk", "slash_spk must not pay the node operator's own key")
    if canonical_treasury_spk is not None and spk != bytes(canonical_treasury_spk):
        raise CovenantError("invalid_slash_spk", "slash_spk is not the canonical treasury / burn script public key")
    return spk


def tn10_slash_script_public_key(address: str) -> bytes:
    """Slash destination SPK of a `kaspatest:` burn / treasury address (TN10 only)."""
    return tn10_script_public_key(address)


def slash_script_public_key(address: str, network: object = NETWORK_BYTE, *, mainnet_enabled: bool = False) -> bytes:
    """Slash destination SPK of a burn / treasury address on `network` (`kaspa:` only with `mainnet_enabled=True`)."""
    return network_script_public_key(address, network_for(network, mainnet_enabled=mainnet_enabled))


@lru_cache(maxsize=1024)
def _redeem(
    node: bytes, slash_spk: bytes, network: bytes, min_stake: int, unbond_age: int, fee: int, state: int
) -> bytes:
    return compile_bytecode(SOURCE, [node, slash_spk, network, min_stake, unbond_age, fee, state])


def _check_stake_params(min_stake_sompi: int, max_miner_fee: int) -> tuple[int, int]:
    fee = require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    min_stake = require_int("min_stake_sompi", min_stake_sompi, minimum=1)
    if min_stake - fee < MIN_OUT:
        raise CovenantError("below_min_out", "min_stake_sompi - max_miner_fee must be >= MIN_OUT (0.2 KAS)")
    return min_stake, fee


def _check_state(state: int) -> int:
    value = require_int("state", state, maximum=STATE_UNBONDING)
    return value


def redeem_script(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    state: int = STATE_ACTIVE,
    canonical_treasury_spk: bytes | None = None,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """Redeem script; argument order matches the `NodeStakingVault` constructor (..., max_miner_fee, init_state).

    Funding always uses `state=STATE_ACTIVE`; `state=STATE_UNBONDING` gives the script `initiate_unbond` must create.
    """
    net = network_for(network, mainnet_enabled=mainnet_enabled)
    node = require_xonly_pubkey("node_pubkey", node_pubkey)
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    unbond_age = require_int("unbond_age_daa", unbond_age_daa, minimum=1)
    slash_spk = validate_slash_spk(
        network_script_public_key(slash_address, net), node_pubkey=node, canonical_treasury_spk=canonical_treasury_spk
    )
    return _redeem(node, slash_spk, net.network_byte, min_stake, unbond_age, fee, _check_state(state))


def vault_script_public_key(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    state: int = STATE_ACTIVE,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """P2SH script public key (u16 version || script) of the stake UTXO in `state`."""
    redeem = redeem_script(
        node_pubkey,
        slash_address,
        min_stake_sompi=min_stake_sompi,
        unbond_age_daa=unbond_age_daa,
        max_miner_fee=max_miner_fee,
        state=state,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_script_public_key(redeem)


def vault_address(
    node_pubkey: bytes,
    slash_address: str,
    *,
    min_stake_sompi: int = MIN_STAKE_SOMPI,
    unbond_age_daa: int = UNBOND_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    state: int = STATE_ACTIVE,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> str:
    """P2SH address of the staking vault in `state` (ACTIVE by default; `kaspatest:` unless mainnet is enabled)."""
    redeem = redeem_script(
        node_pubkey,
        slash_address,
        min_stake_sompi=min_stake_sompi,
        unbond_age_daa=unbond_age_daa,
        max_miner_fee=max_miner_fee,
        state=state,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_address(redeem, resolve_network(network))


def equivocation_digest(
    network: object, covenant_id: bytes, epoch_hash: bytes, payload: bytes, *, mainnet_enabled: bool = False
) -> bytes:
    """The exact 32-byte digest a node signs per (epoch, payload) and `slash` recomputes on-chain."""
    return tagged_digest(
        EQUIVOCATION_TAG_HASH,
        require_network(network, mainnet_enabled=mainnet_enabled),
        require_covenant_id(covenant_id),
        require_bytes("epoch_hash", epoch_hash, 32),
        require_bytes("payload", payload, 32),
    )


def sign_epoch_payload(
    secret: bytes,
    *,
    network: object,
    covenant_id: bytes,
    epoch_hash: bytes,
    payload: bytes,
    aux: bytes = bytes(32),
    mainnet_enabled: bool = False,
) -> bytes:
    """BIP-340 signature of one epoch payload (node operator / tests helper; the gateway holds no node keys)."""
    digest = equivocation_digest(network, covenant_id, epoch_hash, payload, mainnet_enabled=mainnet_enabled)
    return sign_schnorr(digest, secret, aux)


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
    slash_spk: bytes | None = None,
    expected_slash_spk: bytes | None = None,
    mainnet_enabled: bool = False,
) -> EquivocationProof:
    """Check an equivocation proof exactly as `slash` would; raises `CovenantError` on any mismatch.

    Requires network 0x02 (0x01 only with `mainnet_enabled=True`), a non-zero covenant id, `payload_a != payload_b`,
    both Schnorr sigs valid under
    `node_pubkey` and, when `stake_sompi` is given, `stake >= min_stake_sompi` (`under_staked`: such a vault is not
    slashable on-chain). When `slash_spk` is given it must not be `p2pk(node_pubkey)`; when `expected_slash_spk` is
    given, `slash_spk` is required and must equal it.
    """
    net = require_network(network, mainnet_enabled=mainnet_enabled)
    cov = require_covenant_id(covenant_id)
    node = require_xonly_pubkey("node_pubkey", node_pubkey)
    epoch = require_bytes("epoch_hash", epoch_hash, 32)
    pa = require_bytes("payload_a", payload_a, 32)
    pb = require_bytes("payload_b", payload_b, 32)
    sa = require_signature("sig_a", sig_a)
    sb = require_signature("sig_b", sig_b)
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    if expected_slash_spk is not None and slash_spk is None:
        raise CovenantError("invalid_slash_spk", "slash_spk is required when expected_slash_spk is set")
    if slash_spk is not None:
        validate_slash_spk(slash_spk, node_pubkey=node, canonical_treasury_spk=expected_slash_spk)
    if pa == pb:
        raise CovenantError("same_payload", "payload_a and payload_b must differ to prove equivocation")
    min_out: int | None = None
    if stake_sompi is not None:
        min_out = slash_min_output(stake_sompi=stake_sompi, min_stake_sompi=min_stake, max_miner_fee=fee)
    digest_a = equivocation_digest(net, cov, epoch, pa, mainnet_enabled=mainnet_enabled)
    digest_b = equivocation_digest(net, cov, epoch, pb, mainnet_enabled=mainnet_enabled)
    if not schnorr_ok(digest_a, node, sa):
        raise CovenantError("bad_signature", "sig_a does not verify under node_pubkey")
    if not schnorr_ok(digest_b, node, sb):
        raise CovenantError("bad_signature", "sig_b does not verify under node_pubkey")
    return EquivocationProof(cov, node, epoch, pa, pb, digest_a, digest_b, min_out)


def slash_min_output(
    *, stake_sompi: int, min_stake_sompi: int = MIN_STAKE_SOMPI, max_miner_fee: int = MAX_MINER_FEE_SOMPI
) -> int:
    """Smallest slash output `slash` accepts: `stake - max_miner_fee` (requires `stake >= min_stake_sompi`)."""
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    stake = require_int("stake_sompi", stake_sompi, minimum=1)
    if stake < min_stake:
        raise CovenantError("under_staked", "stake is below min_stake_sompi (not slashable on-chain)")
    return stake - fee


def initiate_unbond_min_output(
    *, stake_sompi: int, min_stake_sompi: int = MIN_STAKE_SOMPI, max_miner_fee: int = MAX_MINER_FEE_SOMPI
) -> int:
    """Smallest UNBONDING output `initiate_unbond` accepts: `max(stake - max_miner_fee, min_stake_sompi)`."""
    min_stake, fee = _check_stake_params(min_stake_sompi, max_miner_fee)
    stake = require_int("stake_sompi", stake_sompi, minimum=1)
    if stake <= min_stake:
        raise CovenantError("under_staked", "stake must exceed min_stake_sompi to pay the initiate_unbond miner fee")
    return max(stake - fee, min_stake)


def complete_unbond_allowed(*, state: int, utxo_age_daa: int, unbond_age_daa: int = UNBOND_AGE_DAA) -> bool:
    """Whether `complete_unbond` is spendable: UNBONDING state and `this.ageDaa >= unbond_age_daa`."""
    current = _check_state(state)
    age = require_int("utxo_age_daa", utxo_age_daa)
    return current == STATE_UNBONDING and age >= require_int("unbond_age_daa", unbond_age_daa, minimum=1)
