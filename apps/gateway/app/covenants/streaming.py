"""Streaming micro-call vault (`streaming_vault.sil`): pinning, P2SH derivation, batch voucher digest and verifier.

Live on TESTNET-10 only (KCOS-17); mainnet (0x01) only with an explicit `mainnet_enabled=True`.
Batch voucher digest (byte-identical to the on-chain CSFS check in `batch_close`):

    digest = SHA256(TH || TH || network(1) || cov_id(32) || u64le(sequence) || u64le(batch_calls) || u64le(settled))
    TH     = SHA256(b"KasGate-Streaming-Vault-v1")

The buyer signs `digest` with BIP-340 Schnorr; the seller closes with the highest voucher.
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

SOURCE_PATH: Final = Path(__file__).with_name("streaming_vault.sil")
SOURCE_SHA256: Final = "26a1770f8b69b3e5d3d56fc381dde1049f34034263db624f35a0fbdc2ad06c3a"
SOURCE: Final = load_pinned_source(SOURCE_PATH, SOURCE_SHA256)
DISPATCH_TAGS: Final = MappingProxyType(
    {
        "batch_close": bytes.fromhex("b7c1c244"),
        "coop_close": bytes.fromhex("40e42997"),
        "refund": bytes.fromhex("17a2027b"),
    }
)
STREAMING_TAG: Final = "KasGate-Streaming-Vault-v1"
STREAMING_TAG_HASH: Final = hashlib.sha256(STREAMING_TAG.encode("ascii")).digest()
TIMEOUT_AGE_DAA: Final = 864_000
"""TN10 default buyer-refund age (~24h at 10 BPS). TN10-only; mainnet value reserved for mainnet launch."""

check_dispatch_tags("streaming_vault.sil", SOURCE, [bytes(32), bytes(32), DUMMY_SPK, NETWORK_BYTE, 1, 1], DISPATCH_TAGS)


@lru_cache(maxsize=1024)
def _redeem(buyer: bytes, seller: bytes, treasury_spk: bytes, network: bytes, timeout: int, fee: int) -> bytes:
    return compile_bytecode(SOURCE, [buyer, seller, treasury_spk, network, timeout, fee])


def redeem_script(
    buyer_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    timeout_age_daa: int = TIMEOUT_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """Vault redeem script; constructor order matches `StreamingVault(buyer, seller, treasury_spk, network, ...)`."""
    net = network_for(network, mainnet_enabled=mainnet_enabled)
    buyer = require_xonly_pubkey("buyer_pubkey", buyer_pubkey)
    seller = require_xonly_pubkey("seller_pubkey", seller_pubkey)
    if buyer == seller:
        raise CovenantError("same_party", "buyer and seller keys must differ")
    timeout = require_int("timeout_age_daa", timeout_age_daa, minimum=1)
    fee = require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    treasury_spk = network_script_public_key(treasury_address, net)
    return _redeem(buyer, seller, treasury_spk, net.network_byte, timeout, fee)


def vault_script_public_key(
    buyer_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    timeout_age_daa: int = TIMEOUT_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> bytes:
    """P2SH script public key (u16 version || script) the funding output must carry."""
    redeem = redeem_script(
        buyer_pubkey,
        seller_pubkey,
        treasury_address,
        timeout_age_daa=timeout_age_daa,
        max_miner_fee=max_miner_fee,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_script_public_key(redeem)


def vault_address(
    buyer_pubkey: bytes,
    seller_pubkey: bytes,
    treasury_address: str,
    *,
    timeout_age_daa: int = TIMEOUT_AGE_DAA,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    network: object = NETWORK_BYTE,
    mainnet_enabled: bool = False,
) -> str:
    """P2SH address of the vault (`kaspatest:` by default, `kaspa:` on an explicitly enabled mainnet)."""
    redeem = redeem_script(
        buyer_pubkey,
        seller_pubkey,
        treasury_address,
        timeout_age_daa=timeout_age_daa,
        max_miner_fee=max_miner_fee,
        network=network,
        mainnet_enabled=mainnet_enabled,
    )
    return p2sh_address(redeem, network_for(network, mainnet_enabled=mainnet_enabled))


def batch_voucher_digest(
    network: object,
    covenant_id: bytes,
    sequence: int,
    batch_calls: int,
    settled_sompi: int,
    *,
    mainnet_enabled: bool = False,
) -> bytes:
    """The exact 32-byte digest the buyer signs and `batch_close` recomputes on-chain."""
    net = require_network(network, mainnet_enabled=mainnet_enabled)
    cov = require_covenant_id(covenant_id)
    return tagged_digest(
        STREAMING_TAG_HASH,
        net,
        cov,
        u64le("sequence", sequence),
        u64le("batch_calls", batch_calls),
        u64le("settled_sompi", require_int("settled_sompi", settled_sompi, maximum=MAX_FEE_BASE_SOMPI)),
    )


def sign_streaming_batch_voucher(
    secret: bytes,
    *,
    network: object,
    covenant_id: bytes,
    sequence: int,
    batch_calls: int,
    settled_sompi: int,
    aux: bytes = bytes(32),
    mainnet_enabled: bool = False,
) -> bytes:
    """BIP-340 signature of a batch voucher (buyer SDK / tests helper; the gateway never holds buyer keys)."""
    digest = batch_voucher_digest(
        network, covenant_id, sequence, batch_calls, settled_sompi, mainnet_enabled=mainnet_enabled
    )
    return sign_schnorr(digest, secret, aux)


@dataclass(frozen=True, slots=True)
class StreamingBatchVoucher:
    """A verified batch voucher plus the exact close figures it implies."""

    covenant_id: bytes
    buyer_pubkey: bytes
    sequence: int
    batch_calls: int
    settled_sompi: int
    digest: bytes
    figures: SettlementFigures


def verify_streaming_batch_voucher(
    *,
    network: object,
    covenant_id: bytes,
    buyer_pubkey: bytes,
    sequence: int,
    batch_calls: int,
    settled_sompi: int,
    signature: bytes,
    capacity_sompi: int | None = None,
    max_miner_fee: int = MAX_MINER_FEE_SOMPI,
    previous_sequence: int | None = None,
    previous_settled_sompi: int = 0,
    mainnet_enabled: bool = False,
) -> StreamingBatchVoucher:
    """Check a buyer batch voucher exactly as `batch_close` would; raises `CovenantError` on any mismatch.

    Checks: network 0x02 (0x01 only with `mainnet_enabled=True`),
    32-byte covenant id / x-only key, 64-byte sig, `sequence >= 1`, `batch_calls >= 1`,
    fee / MIN_OUT math, optional capacity and monotonicity against the previously accepted voucher, then Schnorr.
    """
    net = require_network(network, mainnet_enabled=mainnet_enabled)
    cov = require_covenant_id(covenant_id)
    buyer = require_xonly_pubkey("buyer_pubkey", buyer_pubkey)
    sig = require_signature("signature", signature)
    seq = require_int("sequence", sequence, minimum=1)
    calls = require_int("batch_calls", batch_calls, minimum=1)
    settled = require_int("settled_sompi", settled_sompi, minimum=1, maximum=MAX_FEE_BASE_SOMPI)
    if previous_sequence is not None:
        prev = require_int("previous_sequence", previous_sequence)
        if seq <= prev:
            raise CovenantError("stale_sequence", "sequence must be strictly greater than the highest accepted")
    if settled < require_int("previous_settled_sompi", previous_settled_sompi):
        raise CovenantError("settled_decreased", "settled_sompi must not decrease")
    figures = settlement_figures(settled, capacity_sompi, max_miner_fee)
    digest = batch_voucher_digest(net, cov, seq, calls, settled, mainnet_enabled=mainnet_enabled)
    if not schnorr_ok(digest, buyer, sig):
        raise CovenantError("bad_signature", "voucher signature does not verify under the buyer key")
    return StreamingBatchVoucher(cov, buyer, seq, calls, settled, digest, figures)


def coop_close_figures(
    *, settled_sompi: int, capacity_sompi: int, max_miner_fee: int = MAX_MINER_FEE_SOMPI
) -> SettlementFigures:
    """Outputs a `coop_close` must create (same seller / treasury / change rule as `batch_close`)."""
    return settlement_figures(settled_sompi, capacity_sompi, max_miner_fee)


def refund_min_output(*, capacity_sompi: int, max_miner_fee: int = MAX_MINER_FEE_SOMPI) -> int:
    """Smallest sensible buyer refund output (the script itself only checks age + buyer signature)."""
    capacity = require_int("capacity_sompi", capacity_sompi, minimum=1)
    out = capacity - require_int("max_miner_fee", max_miner_fee, maximum=MIN_OUT)
    if out < MIN_OUT:
        raise CovenantError("below_min_out", "refund output would be below MIN_OUT (0.2 KAS)")
    return out
