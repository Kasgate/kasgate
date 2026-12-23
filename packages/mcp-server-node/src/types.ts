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
export const SERVER_VERSION = "0.1.0";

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

export interface SpendLedgerEntry {
  id: string;
  timestampMs: number;
  slug: string;
  amountSompi: string;
  rail: PaymentRail;
  reference: string | null;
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

export interface Parsed402Challenges {
  mppCharge: ParsedMppChallenge | null;
  mppSession: ParsedMppChallenge | null;
  x402: ParsedX402Challenge | null;
  availableRails: PaymentRail[];
  quotedAmountSompi: bigint;
  network: string;
  recipient: string;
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
}
