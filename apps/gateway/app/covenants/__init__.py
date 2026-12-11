"""KasGate covenants v2 (KCOS-17, TESTNET-10 ONLY, KAS-only, no RWA): SilverScript contracts + Python verifiers.

Three pinned contracts (source SHA-256 and entrypoint dispatch tags are checked at import):

- `streaming_vault.sil` / `streaming`: streaming micro-call vault (coop_close, batch_close, refund).
- `node_staking_vault.sil` / `staking`: KasRelay node staking vault (unbond, permissionless equivocation slash).
- `compute_voucher.sil` / `voucher`: covenant-bound KAS compute-credit voucher with CSFS sub-agent delegation.

The gateway holds no keys and never builds, signs or submits a transaction. See `docs/COVENANTS_V2.md`.
"""

from app.covenants._common import (
    ADDRESS_PREFIX,
    COMPILER_VERSION,
    FEE_BPS,
    FEE_DENOMINATOR,
    FEE_PER_MILLE,
    MAX_MINER_FEE_SOMPI,
    MAX_SCRIPT_INT,
    MIN_OUT,
    NETWORK_BYTE,
    NETWORK_ID,
    CovenantError,
    SettlementFigures,
    covenant_fee,
    p2pk_script_public_key,
    require_tn10,
    settlement_figures,
    tn10_p2pk_script_public_key,
    tn10_script_public_key,
)
from app.covenants.params import ContractPin, CovenantParams, DomainTag, EntrypointPin, get_covenant_params
from app.covenants.staking import (
    EQUIVOCATION_TAG,
    MIN_STAKE_SOMPI,
    UNBOND_AGE_DAA,
    EquivocationProof,
    equivocation_digest,
    tn10_slash_script_public_key,
    unbond_allowed,
    verify_equivocation_proof,
)
from app.covenants.staking import vault_address as staking_vault_address
from app.covenants.staking import vault_script_public_key as staking_vault_script_public_key
from app.covenants.streaming import (
    STREAMING_TAG,
    StreamingBatchVoucher,
    batch_voucher_digest,
    coop_close_figures,
    refund_min_output,
    sign_streaming_batch_voucher,
    verify_streaming_batch_voucher,
)
from app.covenants.streaming import TIMEOUT_AGE_DAA as STREAMING_TIMEOUT_AGE_DAA
from app.covenants.streaming import vault_address as streaming_vault_address
from app.covenants.streaming import vault_script_public_key as streaming_vault_script_public_key
from app.covenants.voucher import (
    EXPIRY_AGE_DAA,
    REDEMPTION_TAG,
    TRANSFER_TAG,
    VoucherRedemption,
    VoucherTransfer,
    redemption_digest,
    refund_allowed,
    transfer_digest,
    verify_voucher_redemption,
    verify_voucher_transfer,
    voucher_address,
    voucher_script_public_key,
)

__all__ = [
    "ADDRESS_PREFIX",
    "COMPILER_VERSION",
    "EQUIVOCATION_TAG",
    "EXPIRY_AGE_DAA",
    "FEE_BPS",
    "FEE_DENOMINATOR",
    "FEE_PER_MILLE",
    "MAX_MINER_FEE_SOMPI",
    "MAX_SCRIPT_INT",
    "MIN_OUT",
    "MIN_STAKE_SOMPI",
    "NETWORK_BYTE",
    "NETWORK_ID",
    "REDEMPTION_TAG",
    "STREAMING_TAG",
    "STREAMING_TIMEOUT_AGE_DAA",
    "TRANSFER_TAG",
    "UNBOND_AGE_DAA",
    "ContractPin",
    "CovenantError",
    "CovenantParams",
    "DomainTag",
    "EntrypointPin",
    "EquivocationProof",
    "SettlementFigures",
    "StreamingBatchVoucher",
    "VoucherRedemption",
    "VoucherTransfer",
    "batch_voucher_digest",
    "coop_close_figures",
    "covenant_fee",
    "equivocation_digest",
    "get_covenant_params",
    "p2pk_script_public_key",
    "redemption_digest",
    "refund_allowed",
    "refund_min_output",
    "require_tn10",
    "settlement_figures",
    "sign_streaming_batch_voucher",
    "staking_vault_address",
    "staking_vault_script_public_key",
    "streaming_vault_address",
    "streaming_vault_script_public_key",
    "tn10_p2pk_script_public_key",
    "tn10_script_public_key",
    "tn10_slash_script_public_key",
    "transfer_digest",
    "unbond_allowed",
    "verify_equivocation_proof",
    "verify_streaming_batch_voucher",
    "verify_voucher_redemption",
    "verify_voucher_transfer",
    "voucher_address",
    "voucher_script_public_key",
]
