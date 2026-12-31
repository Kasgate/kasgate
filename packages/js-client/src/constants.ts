/** Protocol constants. Mirrors packages/buyer-sdk/kasgate_client/constants.py and docs/CONTRACTS.md. */

export const SOMPI_PER_KAS = 100_000_000n;
/** Compatibility default for the generic fee helper (1.5 %). Current HTTP 402 payments use FEE_BPS_V2: 1%, rounded up to a whole sompi, with a 0.2 KAS minimum. */
export const PLATFORM_FEE_BPS = 150n;
export const BPS_DENOMINATOR = 10_000n;

// This client always sends X-KasGate-Fee-Version: 2 and validates the advertised extra.feeBps (fail closed outside
// 0..150). Standard HTTP 402 payments charge 1%, rounded up to a whole sompi, with a 0.2 KAS minimum; KasRelay charges
// 1.5% with the same minimum. This client still validates a historical challenge without extra.feeVersion at 150 bps.
export const HEADER_FEE_VERSION = "X-KasGate-Fee-Version";
export const HEADER_EXPECTED_PRICE_SOMPI = "X-KasGate-Expected-Price-Sompi";
export const HEADER_MAX_DRIFT_BPS = "X-KasGate-Max-Drift-Bps";
export const HEADER_MAX_PRICE_SOMPI = "X-KasGate-Max-Price-Sompi";
export const MAX_DRIFT_BPS_LIMIT = 100_000;
export const FEE_VERSION = 2;
export const FEE_BPS_V1 = 150n;
export const FEE_BPS_V2 = 100n;
export const MAX_ADVERTISED_FEE_BPS = 150n;
/** 20 KAS: 402 calls below this are cheaper through vault / voucher (prepaid balance or channel). */
export const DIRECT_L1_MIN_SOMPI = 2_000_000_000n;
/** 0.41 KAS: the smallest settled amount the gateway reports as closable. */
export const MIN_VAULT_CLOSE_SOMPI = 41_000_000n;

export const X402_VERSION = 2;
export const X402_SCHEME = "kaspa-exact-v1";
export const X402_ASSET = "KAS";

export const HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED";
export const HEADER_PAYMENT_SIGNATURE = "PAYMENT-SIGNATURE";
export const HEADER_PAYMENT_RESPONSE = "PAYMENT-RESPONSE";
export const HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash";
export const HEADER_RECEIPT = "X-KasGate-Receipt";
export const RECEIPTS_PATH = "/v1/receipts";

export const NETWORK_TESTNET = "kaspa:testnet-10";
export const ADDRESS_PREFIX_TESTNET = "kaspatest";
export const NETWORK_ID_TESTNET = "testnet-10";
export const NETWORK_MAINNET = "kaspa:mainnet";
export const ADDRESS_PREFIX_MAINNET = "kaspa";
export const NETWORK_ID_MAINNET = "mainnet";

/** A network the core 402 payer supports (mirrors Python `NETWORK_ADDRESS_PREFIX`). */
export type KasGateNetwork = typeof NETWORK_TESTNET | typeof NETWORK_MAINNET;
/** Address prefix (without the colon) per network. */
export const NETWORK_ADDRESS_PREFIX: Readonly<Record<KasGateNetwork, string>> = Object.freeze({
  [NETWORK_TESTNET]: ADDRESS_PREFIX_TESTNET,
  [NETWORK_MAINNET]: ADDRESS_PREFIX_MAINNET,
});
/** Kaspa WASM SDK network id per network. */
export const NETWORK_ID: Readonly<Record<KasGateNetwork, string>> = Object.freeze({
  [NETWORK_TESTNET]: NETWORK_ID_TESTNET,
  [NETWORK_MAINNET]: NETWORK_ID_MAINNET,
});
/** Kaspa WASM SDK network type (`PrivateKey.toAddress`) per network. */
export const NETWORK_TYPE: Readonly<Record<KasGateNetwork, "testnet" | "mainnet">> = Object.freeze({
  [NETWORK_TESTNET]: "testnet",
  [NETWORK_MAINNET]: "mainnet",
});

export function isKasGateNetwork(value: unknown): value is KasGateNetwork {
  return value === NETWORK_TESTNET || value === NETWORK_MAINNET;
}

/** The network of a `kaspa:` / `kaspatest:` address, or undefined for any other prefix. */
export function networkOfAddress(address: string): KasGateNetwork | undefined {
  if (address.startsWith(`${ADDRESS_PREFIX_TESTNET}:`)) return NETWORK_TESTNET;
  if (address.startsWith(`${ADDRESS_PREFIX_MAINNET}:`)) return NETWORK_MAINNET;
  return undefined;
}

export const GATEWAY_MAX_HEADER_BYTES = 40_960;
export const GATEWAY_MAX_RAW_TX_CHARS = 24_000;
export const PAYMENT_PAYLOAD_PREFIX = "kasgate:v1:";
export const DIRECTORY_PATH = "/v1/directory";
export const CATALOG_PATH = "/v1/catalog";
export const WELL_KNOWN_X402_PATH = "/.well-known/x402";
export const CATALOG_DEFAULT_LIMIT = 50;
export const CATALOG_MAX_LIMIT = 200;
export const CATALOG_MAX_PAGES = 100;
export const CATALOG_TIMEOUT_MS = 10_000;
export const MANIFEST_TIMEOUT_MS = 5_000;
// Gateway Settings caps: settlement_timeout_seconds <= 60, upstream_timeout_seconds <= 120.
// The paid retry must outlast settle + upstream; the margin covers input resolution and RTT.
export const GATEWAY_SETTLEMENT_TIMEOUT_MAX_MS = 60_000;
export const GATEWAY_UPSTREAM_TIMEOUT_MAX_MS = 120_000;
export const DEFAULT_PAID_READ_TIMEOUT_MS =
  GATEWAY_SETTLEMENT_TIMEOUT_MAX_MS + GATEWAY_UPSTREAM_TIMEOUT_MAX_MS + 30_000;
export const MIN_CHALLENGE_TTL_SECONDS = 3;
export const DEFAULT_MAX_SIGNATURE_HEADER_BYTES = 12_000;

export const DEFAULT_MAX_PRICE_SOMPI = 2_000_000_000n; // 20 KAS
export const DEFAULT_MIN_OUTPUT_SOMPI = 20_000_000n; // 0.2 KAS floor
export const DEFAULT_MAX_REDELIVERIES = 1;
export const DEFAULT_MIN_CHANGE_SOMPI = 30_000_000n;
export const MAX_INPUT_ADDRESSES = 16;
export const MAX_RETRY_AFTER_SECONDS = 10;
export const DEFAULT_MAX_NETWORK_FEE_SOMPI = 5_000_000n; // 0.05 KAS
export const DEFAULT_UTXO_QUARANTINE_MS = 180_000;

// kasgate-channels-v1 (testnet-10; mainnet behind the explicit `allowMainnet` opt-in). Derived from apps/gateway/app/channels/{covenant,voucher,params}.py
// and packages/buyer-sdk/kasgate_client/{channel_protocol,channel_chain}.py. Do not invent new values.
export const CHANNEL_SCHEME = "kasgate-channel-v1";
export const HEADER_CHANNEL_VOUCHER = "X-KasGate-Channel-Voucher";
export const CHANNEL_VOUCHER_TAG = "KasGate-Channel-Voucher-v1";
/** BIP-340 tagged-hash tag of the `buyer_sig` of `POST /v1/channels` (same construction as the voucher digest). */
export const CHANNEL_OPEN_TAG = "KasGate-Channel-Open-v1";
/** First line of the signed channel-open message. */
export const CHANNEL_OPEN_DOMAIN = "kasgate-channel-open-v1";
/** Second line of the signed channel-open message on testnet-10 (on mainnet the line is `mainnet`). */
export const CHANNEL_OPEN_NETWORK_LINE = "testnet-10";
/** The gateway's slug rule (`SLUG_RE`): 3..64 characters of lowercase letters, digits and inner hyphens. */
export const CHANNEL_SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$/;
/** sha256 of the pinned `channel.sil` every new channel opens on (close fee 1.0 % = 100 bps, floor 0.2 KAS). */
export const CHANNEL_SOURCE_SHA256 =
  "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338";
/** sha256 of the earlier 1.5 % covenant (`channel_v1_150bps.sil`): channels opened on it keep closing at 150 bps. */
export const CHANNEL_LEGACY_SOURCE_SHA256_150BPS =
  "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221";
/** On-chain close fee of the current channel covenant: 100 bps (1.0 %), the GateKeeper rate. */
export const CHANNEL_CLOSE_FEE_BPS = 100n;
/** On-chain close fee of a channel opened on the earlier 1.5 % covenant. */
export const CHANNEL_LEGACY_CLOSE_FEE_BPS = 150n;
/** Close fee rate (bps) by covenant source_sha256. */
export const CHANNEL_CLOSE_FEE_BPS_BY_SOURCE: Readonly<Record<string, bigint>> = Object.freeze({
  [CHANNEL_SOURCE_SHA256]: CHANNEL_CLOSE_FEE_BPS,
  [CHANNEL_LEGACY_SOURCE_SHA256_150BPS]: CHANNEL_LEGACY_CLOSE_FEE_BPS,
});
export const CHANNEL_COMPILER_VERSION =
  "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)";
export const CHANNEL_TIMEOUT_DAA = 864_000n;
export const CHANNEL_SAFETY_MARGIN_DAA = 36_000n;
export const CHANNEL_MIN_CAPACITY_SOMPI = 500_000_000n; // 5 KAS
export const CHANNEL_MAX_MINER_FEE_SOMPI = 2_000_000n;
export const CHANNEL_FEE_FLOOR_SOMPI = DEFAULT_MIN_OUTPUT_SOMPI;
export const CHANNEL_MIN_OUTPUT_SOMPI = DEFAULT_MIN_OUTPUT_SOMPI;
export const MAX_SCRIPT_INT = 2n ** 63n - 1n;
/** Largest `settled` both channel covenants accept: `(2**63 - 1 - 999) / 15`, so `settled * 15 + 999` never overflows int64 (channel.sil MAX_FEE_BASE). */
export const CHANNEL_MAX_FEE_BASE_SOMPI = (MAX_SCRIPT_INT - 999n) / 15n;
/** The all-zero covenant id: what an input without a covenant id resolves to in the script. `channel.sil` rejects it. */
export const CHANNEL_ZERO_COVENANT_ID = "00".repeat(32);
export const MAX_VOUCHER_HEADER_CHARS = 1024;
export const CHANNEL_NETWORK_BYTE_TESTNET = 0x02;
export const CHANNEL_NETWORK_BYTE_MAINNET = 0x01;
/** Canonical channel network names (Python `ChannelNetwork`). */
export type ChannelNetwork = "testnet-10" | "mainnet";
export const CHANNEL_NETWORK_BYTES: Readonly<Record<ChannelNetwork, number>> = Object.freeze({
  "testnet-10": CHANNEL_NETWORK_BYTE_TESTNET,
  mainnet: CHANNEL_NETWORK_BYTE_MAINNET,
});
export const CHANNEL_ADDRESS_PREFIXES: Readonly<Record<ChannelNetwork, string>> = Object.freeze({
  "testnet-10": ADDRESS_PREFIX_TESTNET,
  mainnet: ADDRESS_PREFIX_MAINNET,
});
/** Explains the mainnet channel gate (same wording as the Python SDK). */
export const MAINNET_CHANNEL_OPT_IN_HINT =
  "mainnet channels require an explicit opt-in until the mainnet cutover (allowMainnet: true; Python allow_mainnet=True)";
export const CHANNELS_PARAMS_PATH = "/v1/channels/params";
export const CHANNELS_PATH = "/v1/channels";
export const CHANNEL_OPEN_RETRIES = 4;
export const CHANNEL_OPEN_RETRY_MS = 3_000;

// Feerate clamp (channel_chain.py, PRs #46/#47). MIN_RELAY_FEERATE is sompi per gram.
export const P2PK_BUDGET = 10n;
export const CONTRACT_BUDGET = 60n;
export const GRAMS_PER_BUDGET_UNIT = 100n;
export const FEE_MASS_SLACK = 200n;
export const MAX_STANDARD_MASS = 100_000n;
export const MIN_RELAY_FEERATE = 100n;

export const HEADER_BALANCE_TIMESTAMP = "X-KasGate-Balance-Timestamp";
export const HEADER_BALANCE_SIGNATURE = "X-KasGate-Balance-Signature";
export const PREPAID_BALANCE_READ_PURPOSE = "kasgate:v1:prepaid-balance-read";
export const PREPAID_REFUNDS_READ_PURPOSE = "kasgate:v1:refunds-status-read";
export const PREPAID_REFUND_PURPOSE = "kasgate:v1:prepaid-refund";
export const BALANCE_PATH = "/v1/prepaid/balance";
export const REFUND_STATUS_PATH = "/v1/prepaid/refunds/status";
export const PREPAID_EMPTY_BODY_HASH = "-";

export const HEADER_TRIAL_OFFER = "X-KasGate-Trial-Offer";
export const HEADER_TRIAL_CALL = "X-KasGate-Trial";
export const HEADER_TRIAL_RECEIPT = "X-KasGate-Trial-Receipt";
export const HEADER_TRIAL_LIMIT = "X-KasGate-Trial-Limit";
export const HEADER_TRIAL_REMAINING = "X-KasGate-Trial-Remaining";
export const TRIAL_SCHEME = "kasgate-trial-v1";
export const TRIAL_CALL_PURPOSE = "kasgate:v1:trial-call";
export const TRIAL_CHALLENGE_PATH = "/v1/trials/challenge";
export const TRIAL_STATUS_PATH = "/v1/trials/status";

export const HEADER_CREDIT = "X-KasGate-Credit";
export const CREDIT_CHALLENGE_PATH = "/v1/prepaid/credits/challenge";
export const CREDIT_STATUS_PATH = "/v1/prepaid/credits/status";
export const CREDITS_ACTION = "credits";
export const MAX_CREDIT_HEADER_CHARS = 2048;
export const MAX_STATUS_CREDITS = 100;
export const MAX_CREDIT_CURSOR_CHARS = 512;
export const DEFAULT_CREDIT_PAGE_BUDGET = 10;
export const MAX_CREDIT_PAGE_BUDGET = 100;
export const DEFAULT_CREDIT_STATUS_LIMIT = 10;

export const KASPA_ADDRESS_RE =
  /^(kaspa|kaspatest):[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$/;
export const TX_ID_RE = /^[0-9a-f]{64}$/;
export const NONCE_RE = /^[0-9a-f]{32}$/;
export const SOMPI_STR_RE = /^[1-9][0-9]{0,18}$/;
export const BALANCE_STR_RE = /^(?:0|[1-9][0-9]{0,17})$/;
export const SCHNORR_HEX_RE = /^[0-9a-f]{128}$/;
export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;
export const PROXY_PATH_RE = /^\/p\/([a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9]))(?:[/?].*)?$/;
export const PRIVATE_KEY_RE = /^(?:0x)?([0-9a-fA-F]{64})$/;

export const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS", "PUT", "DELETE"]);
