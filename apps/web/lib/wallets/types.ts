import { NETWORK_FRIENDLY_NAME, normalizeKaswareNetwork } from "../kasware";

export type WalletId = "kasware" | "kastle" | "kaspacom" | "qr";

export type WalletNetworkId =
  | "mainnet"
  | "testnet-10"
  | "testnet-11"
  | "testnet-12"
  | "devnet"
  | "simnet"
  | "unknown";

export interface WalletCapabilities {
  connect: boolean;
  signMessage: boolean;
  sendSingleOutput: boolean;
  sendMultiOutput: boolean;
  networkSwitch: boolean;
}

export interface WalletAccount {
  address: string;
  publicKey?: string;
  network: WalletNetworkId;
}

export interface WalletSendOutput {
  address: string;
  sompi: bigint;
}

export interface WalletSendOptions {
  priorityFeeSompi?: bigint;
  payload?: string;
}

export interface WalletAdapter {
  readonly id: WalletId;
  readonly label: string;
  readonly badgeHint: string;
  readonly installUrl?: string;
  readonly capabilities: WalletCapabilities;
  isAvailable(): boolean;
  connect(expectedGatewayNetwork: string): Promise<WalletAccount>;
  getAccount(): Promise<WalletAccount | null>;
  getNetwork(): Promise<WalletNetworkId>;
  signMessage(message: string, expectedGatewayNetwork?: string): Promise<{ signature: string; publicKey?: string }>;
  sendKaspa(
    toAddress: string,
    sompi: bigint,
    options?: WalletSendOptions & { expectedGatewayNetwork?: string },
  ): Promise<{ txid: string }>;
  sendAtomicTwoOutput?(
    outputs: readonly [WalletSendOutput, WalletSendOutput],
    options?: WalletSendOptions & { expectedGatewayNetwork?: string },
  ): Promise<{ txid: string }>;
  disconnect?(): Promise<void>;
}

export class WalletNetworkMismatchError extends Error {
  readonly code = "wallet_network_mismatch" as const;

  constructor(
    readonly walletLabel: string,
    readonly actual: WalletNetworkId,
    readonly expected: WalletNetworkId,
    message?: string,
  ) {
    const actualName = actual === "unknown" ? "an unknown network" : NETWORK_FRIENDLY_NAME[actual];
    const expectedName = expected === "unknown" ? "the expected Kaspa network" : NETWORK_FRIENDLY_NAME[expected];
    super(
      message ??
        `${walletLabel} is on ${actualName}, but this site uses ${expectedName}. Switch networks in ${walletLabel} and try again.`,
    );
    this.name = "WalletNetworkMismatchError";
  }
}

/** Normalizes any wallet provider network string into a canonical WalletNetworkId. */
export function normalizeWalletNetwork(raw: unknown): WalletNetworkId {
  return normalizeKaswareNetwork(raw);
}

/** Maps a KasGate gateway network id (e.g. "kaspa:testnet-10" or "kaspa:mainnet") to WalletNetworkId. */
export function expectedWalletNetworkId(expectedGatewayNetwork: string): WalletNetworkId {
  const normalized = normalizeWalletNetwork(expectedGatewayNetwork);
  return normalized;
}

/** Returns the expected Kaspa address HRP prefix for a normalized wallet network. */
export function expectedAddressPrefixForNetwork(network: WalletNetworkId): "kaspa:" | "kaspatest:" | null {
  if (network === "mainnet") return "kaspa:";
  if (network === "testnet-10" || network === "testnet-11" || network === "testnet-12") return "kaspatest:";
  return null;
}

/** Infers the network family from a Kaspa address HRP prefix. */
export function inferNetworkFromAddress(address: string): WalletNetworkId {
  const lower = address.trim().toLowerCase();
  if (lower.startsWith("kaspa:")) return "mainnet";
  if (lower.startsWith("kaspatest:")) return "testnet-10";
  if (lower.startsWith("kaspadev:")) return "devnet";
  if (lower.startsWith("kaspasim:")) return "simnet";
  return "unknown";
}

/**
 * Strict fail-closed network guard:
 * Refuses if reported wallet network mismatches expectedGatewayNetwork, OR if a supplied address
 * carries a mismatched HRP prefix (kaspa: vs kaspatest:).
 */
export function assertWalletNetworkMatch(params: {
  walletLabel: string;
  reportedNetwork?: unknown;
  address?: string | null;
  expectedGatewayNetwork: string;
}): WalletNetworkId {
  const expected = expectedWalletNetworkId(params.expectedGatewayNetwork);
  if (expected === "unknown") {
    throw new WalletNetworkMismatchError(
      params.walletLabel,
      "unknown",
      "unknown",
      `${params.walletLabel} could not verify the site network. Refresh the page and try again.`,
    );
  }

  const reported = params.reportedNetwork !== undefined ? normalizeWalletNetwork(params.reportedNetwork) : "unknown";
  if (reported !== "unknown" && reported !== expected) {
    throw new WalletNetworkMismatchError(params.walletLabel, reported, expected);
  }

  if (params.address && typeof params.address === "string" && params.address.trim()) {
    const trimmed = params.address.trim().toLowerCase();
    const expectedPrefix = expectedAddressPrefixForNetwork(expected);
    if (expectedPrefix && !trimmed.startsWith(expectedPrefix)) {
      const inferred = inferNetworkFromAddress(trimmed);
      const expectedName = NETWORK_FRIENDLY_NAME[expected];
      throw new WalletNetworkMismatchError(
        params.walletLabel,
        inferred,
        expected,
        `${params.walletLabel} returned an address that does not match ${expectedName} (expected prefix ${expectedPrefix}). Switch networks in ${params.walletLabel} and try again.`,
      );
    }
  }

  return reported !== "unknown" ? reported : expected;
}
