"""Wave 4B (PR-4B-2): standalone settlement verification engine for the 3-hash non-custodial USDC/USDT rail.

* ``kaspa_l1``: atomic 2-output Kaspa L1 check (swap deposit + protocol fee in ONE accepted transaction).
* ``interface``: the ``DestinationVerifier`` protocol, ``DestinationArrivalProof`` and exact 6-decimal helpers.
* ``evm_base``: USDC on Base (EVM JSON-RPC receipt + ERC-20 ``Transfer`` log decoding).
* ``tron_trc20``: USDT on TRC20 (Tron HTTP API tx info + ``Transfer`` log decoding).
* ``mock``: deterministic offline / TN10 destination verifier.

Read-only and fail closed throughout; nothing here signs, submits or moves funds, and nothing is wired into the
gateway's routes yet (PR-4B-1 owns the swap flow).
"""

from app.settlement_verifier._common import (
    ERC20_TRANSFER_TOPIC0,
    KASPA_MAINNET,
    KASPA_TESTNET_10,
    MAX_RESPONSE_BYTES,
    KaspaNetwork,
    SettlementVerificationError,
    validate_endpoint_url,
)
from app.settlement_verifier.evm_base import (
    BASE_CHAIN_ID,
    BASE_USDC_CONTRACT,
    BASE_USDC_DECIMALS,
    BASE_USDC_RAIL,
    BASE_USDT_CONTRACT,
    BASE_USDT_DECIMALS,
    BASE_USDT_RAIL,
    BNB_CHAIN_ID,
    BNB_USDT_CONTRACT,
    BNB_USDT_DECIMALS,
    BNB_USDT_RAIL,
    BaseUsdcVerifier,
    BaseUsdtVerifier,
    BnbUsdtVerifier,
    HttpxJsonRpcTransport,
    JsonRpcTransport,
)
from app.settlement_verifier.interface import (
    DEFAULT_MIN_CONFIRMATIONS,
    STABLECOIN_DECIMALS,
    DestinationArrivalProof,
    DestinationVerifier,
    atomic_to_usdc_decimal,
    decimal_to_atomic,
    usdc_decimal_to_atomic,
)
from app.settlement_verifier.kaspa_l1 import (
    DEFAULT_MIN_DAA_DEPTH,
    FEE_FLOOR_SOMPI,
    MAX_SWAP_INPUT_SOMPI,
    KaspaEngineTxLookup,
    KaspaL1SettlementVerifier,
    KaspaTxLookup,
    KaspaTxOutput,
    KaspaTxRecord,
    L1SettlementProof,
    RestKaspaTxLookup,
    default_protocol_fee_sompi,
    verify_atomic_l1_settlement,
)
from app.settlement_verifier.mock import (
    FORBIDDEN_RAILS,
    FORBIDDEN_TOKEN_CONTRACTS,
    MOCK_RAIL,
    MockArrival,
    MockDestinationVerifier,
)
from app.settlement_verifier.solana_spl import (
    DEFAULT_SOLANA_MIN_CONFIRMATIONS,
    SOLANA_USDT_DECIMALS,
    SOLANA_USDT_MINT,
    SOLANA_USDT_RAIL,
    SolanaUsdtVerifier,
)
from app.settlement_verifier.tron_trc20 import (
    TRON_MAINNET_GENESIS_BLOCK_ID,
    TRON_USDT_CONTRACT,
    TRON_USDT_DECIMALS,
    TRON_USDT_RAIL,
    HttpxTronTransport,
    TronHttpTransport,
    TronUsdtVerifier,
)

__all__ = [
    "BASE_CHAIN_ID",
    "BASE_USDC_CONTRACT",
    "BASE_USDC_DECIMALS",
    "BASE_USDC_RAIL",
    "BASE_USDT_CONTRACT",
    "BASE_USDT_DECIMALS",
    "BASE_USDT_RAIL",
    "BNB_CHAIN_ID",
    "BNB_USDT_CONTRACT",
    "BNB_USDT_DECIMALS",
    "BNB_USDT_RAIL",
    "DEFAULT_MIN_CONFIRMATIONS",
    "DEFAULT_SOLANA_MIN_CONFIRMATIONS",
    "DEFAULT_MIN_DAA_DEPTH",
    "ERC20_TRANSFER_TOPIC0",
    "FEE_FLOOR_SOMPI",
    "FORBIDDEN_RAILS",
    "FORBIDDEN_TOKEN_CONTRACTS",
    "KASPA_MAINNET",
    "KASPA_TESTNET_10",
    "MAX_RESPONSE_BYTES",
    "MAX_SWAP_INPUT_SOMPI",
    "MOCK_RAIL",
    "SOLANA_USDT_DECIMALS",
    "SOLANA_USDT_MINT",
    "SOLANA_USDT_RAIL",
    "STABLECOIN_DECIMALS",
    "TRON_MAINNET_GENESIS_BLOCK_ID",
    "TRON_USDT_CONTRACT",
    "TRON_USDT_DECIMALS",
    "TRON_USDT_RAIL",
    "BaseUsdcVerifier",
    "BaseUsdtVerifier",
    "BnbUsdtVerifier",
    "DestinationArrivalProof",
    "DestinationVerifier",
    "HttpxJsonRpcTransport",
    "HttpxTronTransport",
    "JsonRpcTransport",
    "KaspaEngineTxLookup",
    "KaspaL1SettlementVerifier",
    "KaspaNetwork",
    "KaspaTxLookup",
    "KaspaTxOutput",
    "KaspaTxRecord",
    "L1SettlementProof",
    "MockArrival",
    "MockDestinationVerifier",
    "RestKaspaTxLookup",
    "SettlementVerificationError",
    "SolanaUsdtVerifier",
    "TronHttpTransport",
    "TronUsdtVerifier",
    "atomic_to_usdc_decimal",
    "decimal_to_atomic",
    "default_protocol_fee_sompi",
    "usdc_decimal_to_atomic",
    "validate_endpoint_url",
    "verify_atomic_l1_settlement",
]
