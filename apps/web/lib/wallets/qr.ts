import { buildKaspaQrUri } from "../kaspa-qr";
import { KASPA_NETWORK } from "../config";
import type { KaspaNetwork } from "../types";
import {
  expectedWalletNetworkId,
  type WalletAccount,
  type WalletAdapter,
  type WalletCapabilities,
  type WalletNetworkId,
  type WalletSendOptions,
} from "./types";

export const QR_WALLET_CAPABILITIES: WalletCapabilities = {
  connect: false,
  signMessage: false,
  sendSingleOutput: true,
  sendMultiOutput: false,
  networkSwitch: false,
};

export const QR_SUPPORTED_WALLETS = [
  "Kaspium",
  "Tangem",
  "Ledger (KasVault)",
  "OneKey",
  "Kaspa NG",
] as const;

export function createQrWalletAdapter(
  onOpenUri?: (uri: string) => void,
): WalletAdapter {
  return {
    id: "qr",
    label: "Pay via QR",
    badgeHint: "Kaspium, Tangem, Ledger, OneKey, Kaspa NG",
    capabilities: QR_WALLET_CAPABILITIES,

    isAvailable(): boolean {
      return true;
    },

    async getNetwork(): Promise<WalletNetworkId> {
      return expectedWalletNetworkId(KASPA_NETWORK);
    },

    async getAccount(): Promise<WalletAccount | null> {
      return null;
    },

    async connect(): Promise<WalletAccount> {
      throw new Error("QR mode does not connect a browser account. Scan the QR code or copy the payment details.");
    },

    async signMessage(): Promise<{ signature: string; publicKey?: string }> {
      throw new Error("QR mode does not sign browser messages. Use a browser wallet or manual signature.");
    },

    async sendKaspa(
      toAddress: string,
      sompi: bigint,
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const network: KaspaNetwork =
        options?.expectedGatewayNetwork === "kaspa:mainnet"
          ? "kaspa:mainnet"
          : options?.expectedGatewayNetwork === "kaspa:testnet-10"
            ? "kaspa:testnet-10"
            : KASPA_NETWORK;
      const uri = buildKaspaQrUri({
        address: toAddress,
        amountSompi: sompi,
        network,
        message: options?.payload,
      });
      if (onOpenUri) {
        onOpenUri(uri);
      } else if (typeof window !== "undefined") {
        window.location.assign(uri);
      }
      throw new Error("QR handoff opened. Complete the transfer in your mobile or hardware wallet.");
    },
  };
}
