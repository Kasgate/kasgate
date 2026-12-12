"""Covenant-bound KAS compute-credit voucher (`compute_voucher.sil`): pinning, P2SH, transfer and redemption.

TESTNET-10 ONLY (KCOS-17), KAS-only (no KCC-20 indexer/standard on TN10). Deterministic CSFS delegation:

    transfer   = SHA256(TT || TT || network(1) || cov_id(32) || holder(32) || sub_agent(32) || u64le(cap))
                 TT = SHA256(b"KasGate-Compute-Voucher-Transfer-v1"), signed by the holder (parent agent)
    redemption = SHA256(TR || TR || network(1) || cov_id(32) || redeemer(32) || u64le(sequence) || u64le(amount))
                 TR = SHA256(b"KasGate-Compute-Voucher-v1"), signed by the redeemer (holder or delegated sub-agent)

Both digests are bound to the voucher UTXO's covenant id (`OpInputCovenantId`). The seller redeems with
`redeem` (holder-signed) or `redeem_delegated` (holder transfer + sub-agent redemption, `amount <= cap`); the
holder reclaims unspent credit with `refund` once the UTXO is `expiry_age_daa` old.

Single-spend, single active redeemer: the voucher UTXO is spent exactly once. One redemption settles it (seller
`amount - fee`, treasury `fee`, change back to the holder) and the voucher is gone. `amount` is the total the seller
settles in that one spend, not a running balance across spends. The gateway must therefore accept redemptions from
exactly ONE active redeemer per voucher (the holder directly OR one delegated sub-agent, never both, never two
sub-agents concurrently); pass `active_redeemer_pubkey` to `verify_voucher_redemption` to enforce it. Otherwise a seller
settling one redeemer's calls would forfeit every other redeemer's unsettled calls.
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
    MAX_FEE_BASE_SOMPI,
    MAX_MINER_FEE_SOMPI,
    MIN_OUT,
    NETWORK_BYTE,
    CovenantError,
    SettlementFigures,
    check_dispatch_tags,
    compile_bytecode,
    covenant_fee,
    load_pinned_source,
    network_for,
    network_script_public_key,
    p2sh_address,
    p2sh_script_public_key,
    require_covenant_id,
    require_int,
    require_network,
    require_signature,
    require_xonly_pubkey,
    schnorr_ok,
    settlement_figures,
    tagged_digest,
    u64le,
)

SOURCE_PATH: Final = Path(__file__).with_name("compute_voucher.sil")
SOURCE_SHA256: Final = "a123d0a5bd1269e37a85d1fc965191708885113c31b0ba49a62cfb1840d2273a"
SOURCE: Final = load_pinned_source(SOURCE_PATH, SOURCE_SHA256)
DISPATCH_TAGS: Final = MappingProxyType(
    {
        "redeem": bytes.fromhex("699e356e"),
        "redeem_delegated": bytes.fromhex("0e3c104e"),
        "refund": bytes.fromhex("17a2027b"),
    }
)
TRANSFER_TAG: Final = "KasGate-Compute-Voucher-Transfer-v1"
TRANSFER_TAG_HASH: Final = hashlib.sha256(TRANSFER_TAG.encode("ascii")).digest()
REDEMPTION_TAG: Final = "KasGate-Compute-Voucher-v1"
REDEMPTION_TAG_HASH: Final = hashlib.sha256(REDEMPTION_TAG.encode("ascii")).digest()
EXPIRY_AGE_DAA: Final = 864_000
"""TN10 default expiry age (~24h at 10 BPS). TN10-only; mainnet value reserved for mainnet launch."""

check_dispatch_tags("compute_voucher.sil", SOURCE, [bytes(32), bytes(32), DUMMY_SPK, NETWORK_BYTE, 1, 1], DISPATCH_TAGS)


@lru_cache(maxsize=1024)
def _redeem(holder: bytes, seller: bytes, treasury_spk: bytes, network: bytes, expiry: int, fee: int) -> bytes:
    return compile_bytecode(SOURCE, [holder, seller, treasury_spk, network, expiry, fee])


def redeem_script(
    holder_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    expiry_age_daa: int = EXPIRY_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """Redeem script; order matches `ComputeVoucher(holder, seller, treasury_spk, network, expiry_age_daa, fee)`."""
    net = network_for(network, mainnet_enabled=mainnet_enabled)
    holder = require_xonly_pubkey("holder_pubkey", holder_pubkey)
    seller = require_xonly_pubkey("seller_pubkey", seller_pubkey)
    if holder == seller:
        raise CovenantError("same_party", "holder and seller keys must differ")
    expiry = require_int("expiry_age_daa", expiry_age_daa, minimum=1)
    fee = require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    treasury_spk = network_script_public_key(treasury_address, net)
    return _redeem(holder, seller, treasury_spk, net.network_byte, expiry, fee)


def voucher_script_public_key(
    holder_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    expiry_age_daa: int = EXPIRY_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """P2SH script public key (u16 version || script) the voucher funding output must carry."""
    redeem = redeem_script(
        holder_pubkey,
        seller_pubkey,
        treasury_address,
        expiry_age_daa=expiry_age_daa,
        max_miner_fee=max_miner_fee,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_script_public_key(redeem)


def voucher_address(
    holder_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    expiry_age_daa: int = EXPIRY_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> str:
    """P2SH address of the compute voucher (`kaspatest:` by default, `kaspa:` on an explicitly enabled mainnet)."""
    redeem = redeem_script(
        holder_pubkey,
        seller_pubkey,
        treasury_address,
        expiry_age_daa=expiry_age_daa,
        max_miner_fee=max_miner_fee,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_address(redeem, network_for(network, mainnet_enabled=mainnet_enabled))


def transfer_digest(
    network: object,
    covenant_id: bytes,
    holder_pubkey: bytes,
    sub_agent_pubkey: bytes,
    cap_sompi: int,
    *,
    mainnet_enabled: bool = False,
) -> bytes:
    """Exact 32-byte digest the holder signs to delegate up to `cap_sompi` to `sub_agent_pubkey`."""
    return tagged_digest(
        TRANSFER_TAG_HASH,
        require_network(network, mainnet_enabled=mainnet_enabled),
        require_covenant_id(covenant_id),
        require_xonly_pubkey("holder_pubkey", holder_pubkey),
        require_xonly_pubkey("sub_agent_pubkey", sub_agent_pubkey),
        u64le("cap_sompi", cap_sompi),
    )


def redemption_digest(
    network: object,
    covenant_id: bytes,
    redeemer_pubkey: bytes,
    sequence: int,
    amount_sompi: int,
    *,
    mainnet_enabled: bool = False,
) -> bytes:
    """Exact 32-byte digest the redeemer signs: `amount_sompi` is what the single settling spend pays, at `sequence`."""
    return tagged_digest(
        REDEMPTION_TAG_HASH,
        require_network(network, mainnet_enabled=mainnet_enabled),
        require_covenant_id(covenant_id),
        require_xonly_pubkey("redeemer_pubkey", redeemer_pubkey),
        u64le("sequence", sequence),
        u64le("amount_sompi", require_int("amount_sompi", amount_sompi, maximum=MAX_FEE_BASE_SOMPI)),
    )


def sign_voucher_transfer(
    secret: bytes,
    *,
    network: object,
    covenant_id: bytes,
    holder_pubkey: bytes,
    sub_agent_pubkey: bytes,
    cap_sompi: int,
    aux: bytes = bytes(32),
    mainnet_enabled: bool = False,
) -> bytes:
    """Holder signature of a transfer (agent SDK / tests helper; the gateway holds no agent keys)."""
    digest = transfer_digest(
        network, covenant_id, holder_pubkey, sub_agent_pubkey, cap_sompi, mainnet_enabled=mainnet_enabled
    )
    return sign_schnorr(digest, secret, aux)


def sign_voucher_redemption(
    secret: bytes,
    *,
    network: object,
    covenant_id: bytes,
    redeemer_pubkey: bytes,
    sequence: int,
    amount_sompi: int,
    aux: bytes = bytes(32),
    mainnet_enabled: bool = False,
) -> bytes:
    """Redeemer signature of a redemption (agent SDK / tests helper)."""
    digest = redemption_digest(
        network, covenant_id, redeemer_pubkey, sequence, amount_sompi, mainnet_enabled=mainnet_enabled
    )
    return sign_schnorr(digest, secret, aux)


@dataclass(frozen=True, slots=True)
class VoucherTransfer:
    """A verified parent -> sub-agent delegation."""

    covenant_id: bytes
    holder_pubkey: bytes
    sub_agent_pubkey: bytes
    cap_sompi: int
    signature: bytes
    digest: bytes


@dataclass(frozen=True, slots=True)
class VoucherRedemption:
    """A verified redemption plus the exact outputs `redeem` / `redeem_delegated` must create."""

    covenant_id: bytes
    redeemer_pubkey: bytes
    delegated: bool
    sequence: int
    amount_sompi: int
    digest: bytes
    figures: SettlementFigures


def verify_voucher_transfer(
    *,
    network: object,
    covenant_id: bytes,
    holder_pubkey: bytes,
    sub_agent_pubkey: bytes,
    cap_sompi: int,
    signature: bytes,
    voucher_value_sompi: int | None = None,
    mainnet_enabled: bool = False,
) -> VoucherTransfer:
    """Check a holder -> sub-agent delegation as `redeem_delegated` would; raises `CovenantError`."""
    net = require_network(network, mainnet_enabled=mainnet_enabled)
    cov = require_covenant_id(covenant_id)
    holder = require_xonly_pubkey("holder_pubkey", holder_pubkey)
    sub_agent = require_xonly_pubkey("sub_agent_pubkey", sub_agent_pubkey)
    sig = require_signature("signature", signature)
    cap = require_int("cap_sompi", cap_sompi, minimum=1)
    if sub_agent == holder:
        raise CovenantError("self_transfer", "sub_agent_pubkey must differ from holder_pubkey")
    if cap - covenant_fee(cap) < MIN_OUT:
        raise CovenantError("below_min_out", "cap is too small to ever redeem (seller output < MIN_OUT after fee)")
    if voucher_value_sompi is not None and cap > require_int("voucher_value_sompi", voucher_value_sompi, minimum=1):
        raise CovenantError("over_capacity", "cap exceeds the voucher UTXO value")
    digest = transfer_digest(net, cov, holder, sub_agent, cap, mainnet_enabled=mainnet_enabled)
    if not schnorr_ok(digest, holder, sig):
        raise CovenantError("bad_signature", "transfer signature does not verify under the holder key")
    return VoucherTransfer(cov, holder, sub_agent, cap, sig, digest)


def verify_voucher_redemption(
    *,
    network: object,
    covenant_id: bytes,
    holder_pubkey: bytes,
    redeemer_pubkey: bytes,
    sequence: int,
    amount_sompi: int,
    signature: bytes,
    transfer: VoucherTransfer | None = None,
    voucher_value_sompi: int | None = None,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    previous_sequence: int | None = None,
    previous_amount_sompi: int = 0,
    active_redeemer_pubkey: bytes | str | None = None,
    mainnet_enabled: bool = False,
) -> VoucherRedemption:
    """Check a redemption as `redeem` (redeemer == holder) or `redeem_delegated` (a verified `transfer` to
    the redeemer, `amount <= cap`) would; raises `CovenantError` on any mismatch.

    `active_redeemer_pubkey`: the one redeemer the gateway has bound to this voucher (single active redeemer
    invariant). When set, any other redeemer is rejected with `redeemer_mismatch`.
    """
    net = require_network(network, mainnet_enabled=mainnet_enabled)
    cov = require_covenant_id(covenant_id)
    holder = require_xonly_pubkey("holder_pubkey", holder_pubkey)
    redeemer = require_xonly_pubkey("redeemer_pubkey", redeemer_pubkey)
    sig = require_signature("signature", signature)
    seq = require_int("sequence", sequence, minimum=1)
    amount = require_int("amount_sompi", amount_sompi, minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    if active_redeemer_pubkey is not None:
        active = require_xonly_pubkey("active_redeemer_pubkey", active_redeemer_pubkey)
        if active != redeemer:
            raise CovenantError("redeemer_mismatch", "voucher is bound to a different active redeemer")
    delegated = redeemer != holder
    if delegated:
        if transfer is None:
            raise CovenantError("missing_transfer", "a sub-agent redemption needs the holder's transfer")
        if transfer.covenant_id != cov or transfer.holder_pubkey != holder or transfer.sub_agent_pubkey != redeemer:
            raise CovenantError("transfer_mismatch", "transfer is for another voucher, holder or sub-agent")
        # Re-verify so a hand-built VoucherTransfer cannot bypass the holder signature.
        verify_voucher_transfer(
            network=net,
            mainnet_enabled=mainnet_enabled,
            covenant_id=cov,
            holder_pubkey=holder,
            sub_agent_pubkey=redeemer,
            cap_sompi=transfer.cap_sompi,
            signature=transfer.signature,
        )
        if amount > transfer.cap_sompi:
            raise CovenantError("over_cap", "amount exceeds the delegated cap")
    elif transfer is not None:
        raise CovenantError("transfer_mismatch", "a holder redemption must not carry a transfer")
    if previous_sequence is not None and seq <= require_int("previous_sequence", previous_sequence):
        raise CovenantError("stale_sequence", "sequence must be strictly greater than the highest accepted")
    if amount < require_int("previous_amount_sompi", previous_amount_sompi):
        raise CovenantError("amount_decreased", "amount_sompi must not decrease")
    figures = settlement_figures(amount, voucher_value_sompi, max_miner_fee)
    digest = redemption_digest(net, cov, redeemer, seq, amount, mainnet_enabled=mainnet_enabled)
    if not schnorr_ok(digest, redeemer, sig):
        raise CovenantError("bad_signature", "redemption signature does not verify under the redeemer key")
    return VoucherRedemption(cov, redeemer, delegated, seq, amount, digest, figures)


def refund_allowed(*, utxo_age_daa: int, expiry_age_daa: int = EXPIRY_AGE_DAA) -> bool:
    """Whether the holder `refund` is spendable: `this.ageDaa >= expiry_age_daa`."""
    age = require_int("utxo_age_daa", utxo_age_daa)
    return age >= require_int("expiry_age_daa", expiry_age_daa, minimum=1)
