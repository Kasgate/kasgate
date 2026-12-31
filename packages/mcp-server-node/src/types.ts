/** Shared types and network constants for @kasgate/mcp-server. */

export type NetworkName = "mainnet" | "testnet-10";
export type CaipNetwork = "kaspa:mainnet" | "kaspa:testnet-10";
export type AllowlistMode = "open" | "strict";
export type HttpMethod = "GET" | "POST" | "PUT" | "DELETE";
export type PaymentRail = "mpp-session" | "mpp-charge" | "x402";

export const SOMPI_PER_KAS = 100_000_000n;
export const DEFAULT_MAX_PER_PAYMENT_KAS = "5";
export const DEFAULT_DAILY_CAP_KAS = "25";
export const ROLLING_WINDOW_MS = 24 * 60 * 60 * 1000;
export const SERVER_NAME = "@kasgate/mcp-server";
export const SERVER_VERSION = "0.1.6";

export const NETWORK_CONFIG: Record<
  NetworkName,
  {
    readonly caip: CaipNetwork;
    readonly addressPrefix: string;
    readonly defaultGatewayUrl: string;
    readonly kaspaApiUrl: string;
  }
> = {
  mainnet: {
    caip: "kaspa:mainnet",
    addressPrefix: "kaspa:",
    defaultGatewayUrl: "https://gw.kasgate.app",
    kaspaApiUrl: "https://api.kaspa.org",
  },
  "testnet-10": {
    caip: "kaspa:testnet-10",
    addressPrefix: "kaspatest:",
    defaultGatewayUrl: "https://gw-testnet.kasgate.app",
    kaspaApiUrl: "https://api-tn10.kaspa.org",
  },
};

export interface WalletPolicy {
  maxPerPaymentKas: string;
  dailyCapKas: string;
  allowlistMode: AllowlistMode;
  allowedSlugs: string[];
}

export interface WalletFile {
  version: 1;
  network: NetworkName;
  privateKeyHex: string;
  address: string;
  gatewayUrl?: string;
  createdAt: string;
  policy: WalletPolicy;
}

export type LedgerAsset = "KAS" | "KUSDT";

export interface KusdtSettlementReceiptBlock {
  covenant_id: string;
  amount_units: number;
  decimals: 6;
  output_index: number;
  txid: string;
  network: "kaspa:testnet-10";
}

export interface SpendLedgerEntry {
  id: string;
  timestampMs: number;
  slug: string;
  amountSompi: string;
  rail: PaymentRail;
  reference: string | null;
  asset?: LedgerAsset;
  amountUnits?: string;
  agentKeyId?: string | null;
  agentLabel?: string | null;
  /** sha256 hex id of the agent budget key that paid (never the raw key). */
  budgetKeyId?: string | null;
  /** Present and "reserved" while a payment is in flight; removed on commit. */
  state?: "reserved";
}

export interface SpendLedgerFile {
  version: 1;
  entries: SpendLedgerEntry[];
}

export interface PolicyEvaluation {
  allowed: boolean;
  withinPerPaymentCap: boolean;
  withinDailyCap: boolean;
  allowedByAllowlist: boolean;
  reasons: string[];
}

export interface SpendHeadroom {
  dailyUsedSompi: string;
  dailyUsedKas: string;
  dailyRemainingSompi: string;
  dailyRemainingKas: string;
  dailyCapSompi: string;
  dailyCapKas: string;
  maxPerPaymentSompi: string;
  maxPerPaymentKas: string;
  txCount24h: number;
}

export interface DirectoryEntry {
  slug: string;
  title: string;
  description: string | null;
  category: string | null;
  priceKas: string | null;
  priceSompi: string | null;
  methods: string[];
  network: string | null;
  paidUrl: string;
  /** JSON Schema of the listing query parameters, or null when the directory omitted it. */
  input_schema: Record<string, unknown> | null;
  /** Working sample call URL, or null when the directory omitted it. */
  example_url: string | null;
  /** Payment destination mode when published (for example static or per_request_402), otherwise null. */
  pay_to_mode: string | null;
}

export interface MppChargeDetails {
  network: string;
  paymentId: string | null;
  merchantAddress: string;
  merchantAmountSompi: string;
  feeAddress: string | null;
  feeAmountSompi: string;
  memo: string;
}

export interface MppSessionDetails {
  network: string;
  sessionType: string;
  nonce: string;
  depositUrl: string | null;
}

export interface ParsedMppChallenge {
  id: string;
  realm: string;
  method: "kaspa";
  intent: "charge" | "session";
  expires: string;
  requestB64: string;
  digest: string | null;
  amountSompi: bigint;
  currency: string;
  recipient: string;
  network: string;
  chargeDetails: MppChargeDetails | null;
  sessionDetails: MppSessionDetails | null;
}

export interface ParsedX402Challenge {
  x402Version: number;
  network: string;
  scheme: string;
  amountSompi: bigint;
  payTo: string;
  nonce: string;
  expiresAt: string | null;
  feeTo: string | null;
  feeAmountSompi: bigint;
  merchantAmountSompi: bigint;
  rawAccept: Record<string, unknown>;
}

export interface ParsedPrepaidOffer {
  scheme: "kasgate-prepaid-v1";
  network: string;
  amountSompi: bigint;
  payTo: string;
  merchantId: string;
  prepaidOnly: boolean;
  minDepositSompi: bigint;
  depositQuoteUrl: string;
  depositUrl: string;
  challengeUrl: string;
  balanceUrl: string;
  fundAndPayUrl: string | null;
}

export interface ParsedChannelOffer {
  scheme: "kasgate-channel-v1";
  network: string;
  priceSompi: bigint;
  paramsUrl: string;
  openUrl: string;
  oneStepSupported: boolean;
}

export interface Parsed402Challenges {
  mppCharge: ParsedMppChallenge | null;
  mppSession: ParsedMppChallenge | null;
  x402: ParsedX402Challenge | null;
  prepaidOffer?: ParsedPrepaidOffer | null;
  channelOffer?: ParsedChannelOffer | null;
  availableRails: PaymentRail[];
  quotedAmountSompi: bigint;
  network: string;
  recipient: string;
}

export interface FundAndPayOptions {
  slug: string;
  subpath?: string;
  method?: HttpMethod;
  body?: unknown;
  headers?: Record<string, string>;
  depositAmountSompi?: bigint;
  idempotencyKey?: string;
}

export interface FundAndPayResult extends PaidCallResult {
  mode: "one-step" | "two-step-fallback";
  idempotencyKey: string;
  depositTxId: string | null;
  debitId: string | null;
  balanceSompi: string | null;
}

export interface QuoteResult {
  slug: string;
  subpath: string | null;
  url: string;
  status: number;
  paymentRequired: boolean;
  priceSompi: string;
  priceKas: string;
  network: string;
  recipient: string | null;
  availableRails: PaymentRail[];
  policy: PolicyEvaluation;
  spendHeadroom: SpendHeadroom;
}

export interface PaymentMetadata {
  rail: PaymentRail;
  txid: string | null;
  reference: string | null;
  amountSompi: string;
  amountKas: string;
  receipt: Record<string, unknown> | null;
  receiptPresent: boolean;
}

export interface PaidCallResult {
  slug: string;
  url: string;
  status: number;
  headers: Record<string, string>;
  body: unknown;
  payment: PaymentMetadata | null;
  spendHeadroom: SpendHeadroom;
}

export interface AgentKeyPublicSummary {
  agentKeyId: string;
  label: string;
  ownerPubkey: string;
  agentPubkey: string;
  network: NetworkName;
  maxPerPaymentSompi: string;
  maxPerPaymentKas: string;
  dailyCapSompi: string;
  dailyCapKas: string;
  dailyCapKusdtUnits?: string;
  allowedSlugs: string[];
  tags: string[];
  issuedAt: string;
  expiresAt: string;
  revoked: boolean;
  expired: boolean;
}

export interface WalletStatusResult {
  address: string;
  network: NetworkName;
  caipNetwork: CaipNetwork;
  gatewayUrl: string;
  balanceSompi: string | null;
  balanceKas: string | null;
  policy: WalletPolicy;
  spend24h: {
    usedSompi: string;
    usedKas: string;
    remainingSompi: string;
    remainingKas: string;
    txCount: number;
  };
  mode?: "treasury-wallet" | "agent-sub-key";
  agentKey?: AgentKeyPublicSummary | null;
}

export interface AgentDelegationPayload {
  version: 1;
  agentKeyId: string;
  label: string;
  ownerPubkey: string;
  agentPubkey: string;
  network: NetworkName;
  maxPerPaymentSompi: string;
  dailyCapSompi: string;
  dailyCapKusdtUnits?: string;
  allowedSlugs: string[];
  tags: string[];
  issuedAt: string;
  expiresAt: string;
}

export interface AgentDelegationAttestation extends AgentDelegationPayload {
  ownerSignature: string;
}

export interface AgentKeyFile {
  version: 1;
  agentKeyId: string;
  label: string;
  network: NetworkName;
  privateKeyHex: string;
  address: string;
  attestation: AgentDelegationAttestation;
  gatewayUrl?: string;
}

export interface RevokedAgentKeyEntry {
  agentKeyId: string;
  revokedAt: string;
  reason?: string;
}

export interface RevocationListFile {
  version: 1;
  revoked: RevokedAgentKeyEntry[];
}

export interface EarnLedgerEntry {
  receiptId: string;
  timestampMs: number;
  settledAt: string;
  endpointSlug: string;
  amountSompi: string;
  asset?: LedgerAsset;
  amountUnits?: string;
  kusdtSettlement?: KusdtSettlementReceiptBlock | null;
  destination: string;
  responseSha256: string;
  scheme: string;
  keyId: string;
  agentKeyId: string | null;
  txid: string | null;
}

export interface EarnLedgerFile {
  version: 1;
  entries: EarnLedgerEntry[];
}

export interface UnifiedLedgerRow {
  type: "spend" | "earn";
  id: string;
  timestampMs: number;
  timestampIso: string;
  agentKeyId: string | null;
  slug: string;
  amountSompi: string;
  amountKas: string;
  railOrScheme: string;
  reference: string | null;
  destination: string | null;
}

export interface AgentBucketSummary {
  agentKeyId: string;
  spendTotalSompi: string;
  spendTotalKas: string;
  earnTotalSompi: string;
  earnTotalKas: string;
  netSompi: string;
  netKas: string;
  spendCount: number;
  earnCount: number;
}

export interface AgentLedgerSummaryResult {
  mode: "treasury-wallet" | "agent-sub-key";
  filterAgentKeyId: string | null;
  activeAgentKey: AgentKeyPublicSummary | null;
  spendTotalSompi: string;
  spendTotalKas: string;
  earnTotalSompi: string;
  earnTotalKas: string;
  netSompi: string;
  netKas: string;
  spendTotalKusdtUnits?: string;
  spendTotalKusdt?: string;
  earnTotalKusdtUnits?: string;
  earnTotalKusdt?: string;
  netKusdtUnits?: string;
  netKusdt?: string;
  spendCount: number;
  earnCount: number;
  spendHeadroom: SpendHeadroom;
  byAgentKey: AgentBucketSummary[];
}
