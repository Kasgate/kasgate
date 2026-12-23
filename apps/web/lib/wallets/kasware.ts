import { KASPA_NETWORK } from "../config";
import {
  getKasware,
  isPublicKey,
  isSignatureToken,
  txIdFromSendResult,
  type KaswareProvider,
} from "../kasware";
import {
  assertWalletNetworkMatch,
  normalizeWalletNetwork,
  type WalletAccount,
  type WalletAdapter,
  type WalletCapabilities,
  type WalletNetworkId,
  type WalletSendOptions,
  type WalletSendOutput,
} from "./types";

interface ExtendedKaswareProvider extends KaswareProvider {
  sendKaspaMulti?: (
    outputs: { address: string; amount: number }[],
    options?: { priorityFee?: number; payload?: string },
  ) => Promise<unknown>;
  disconnect?: () => Promise<void>;
}

function getExtendedKasware(): ExtendedKaswareProvider | null {
  return getKasware() as ExtendedKaswareProvider | null;
}

export const KASWARE_CAPABILITIES: WalletCapabilities = {
  connect: true,
  signMessage: true,
  sendSingleOutput: true,
  sendMultiOutput: false,
  networkSwitch: false,
};

export function createKaswareAdapter(
  providerFactory: () => ExtendedKaswareProvider | null = getExtendedKasware,
): WalletAdapter {
  let cachedNetwork: string = KASPA_NETWORK;

  async function readReportedNetwork(provider: ExtendedKaswareProvider): Promise<unknown> {
    if (typeof provider.getNetwork !== "function") return undefined;
    try {
      return await provider.getNetwork();
    } catch {
      return undefined;
    }
  }

  return {
    id: "kasware",
    label: "KasWare",
    badgeHint: "Browser extension",
    installUrl: "https://www.kasware.xyz/",
    capabilities: KASWARE_CAPABILITIES,

    isAvailable(): boolean {
      return providerFactory() !== null;
    },

    async getNetwork(): Promise<WalletNetworkId> {
      const provider = providerFactory();
      if (!provider) return "unknown";
      return normalizeWalletNetwork(await readReportedNetwork(provider));
    },

    async getAccount(): Promise<WalletAccount | null> {
      const provider = providerFactory();
      if (!provider || typeof provider.getAccounts !== "function") return null;
      const accounts = await provider.getAccounts();
      const address = accounts?.[0]?.trim();
      if (!address) return null;
      const network = normalizeWalletNetwork(await readReportedNetwork(provider));
      let publicKey: string | undefined;
      if (typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }
      return { address, publicKey, network };
    },

    async connect(expectedGatewayNetwork: string): Promise<WalletAccount> {
      cachedNetwork = expectedGatewayNetwork;
      const provider = providerFactory();
      if (!provider) {
        throw new Error("KasWare extension is not detected in this browser.");
      }
      const reportedBefore = await readReportedNetwork(provider);
      assertWalletNetworkMatch({
        walletLabel: "KasWare",
        reportedNetwork: reportedBefore,
        expectedGatewayNetwork,
      });

      const accounts = await provider.requestAccounts();
      const address = accounts?.[0]?.trim();
      if (!address) {
        throw new Error("KasWare returned no account.");
      }

      const reportedAfter = await readReportedNetwork(provider);
      const network = assertWalletNetworkMatch({
        walletLabel: "KasWare",
        reportedNetwork: reportedAfter ?? reportedBefore,
        address,
        expectedGatewayNetwork,
      });

      let publicKey: string | undefined;
      if (typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }

      return { address, publicKey, network };
    },

    async signMessage(
      message: string,
      expectedGatewayNetwork: string = cachedNetwork,
    ): Promise<{ signature: string; publicKey?: string }> {
      const provider = providerFactory();
      if (!provider) {
        throw new Error("KasWare extension is not detected in this browser.");
      }
      const reported = await readReportedNetwork(provider);
      const accounts = typeof provider.getAccounts === "function" ? await provider.getAccounts() : [];
      assertWalletNetworkMatch({
        walletLabel: "KasWare",
        reportedNetwork: reported,
        address: accounts?.[0] ?? null,
        expectedGatewayNetwork,
      });

      const rawSig = await provider.signMessage(message, { type: "auto" });
      if (typeof rawSig !== "string" || !isSignatureToken(rawSig)) {
        throw new Error("KasWare returned an unexpected signature format.");
      }

      let publicKey: string | undefined;
      if (typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }

      return { signature: rawSig.trim(), publicKey };
    },

    async sendKaspa(
      toAddress: string,
      sompi: bigint,
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const provider = providerFactory();
      if (!provider || typeof provider.sendKaspa !== "function") {
        throw new Error("KasWare sendKaspa is not available in this browser.");
      }
      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const reported = await readReportedNetwork(provider);
      assertWalletNetworkMatch({
        walletLabel: "KasWare",
        reportedNetwork: reported,
        address: toAddress,
        expectedGatewayNetwork: expected,
      });

      const numericSompi = Number(sompi);
      if (sompi <= 0n || !Number.isSafeInteger(numericSompi)) {
        throw new Error("Payment amount is out of range for KasWare.");
      }

      const accounts = await provider.requestAccounts();
      const sender = accounts?.[0]?.trim();
      assertWalletNetworkMatch({
        walletLabel: "KasWare",
        reportedNetwork: await readReportedNetwork(provider),
        address: sender,
        expectedGatewayNetwork: expected,
      });

      const sendOptions =
        options?.priorityFeeSompi !== undefined || options?.payload
          ? {
              ...(options.priorityFeeSompi !== undefined ? { priorityFee: Number(options.priorityFeeSompi) } : {}),
              ...(options.payload ? { payload: options.payload } : {}),
            }
          : undefined;

      const raw = await provider.sendKaspa(toAddress.trim(), numericSompi, sendOptions);
      const txid = txIdFromSendResult(raw);
      if (!txid) {
        throw new Error("KasWare did not return a valid transaction ID.");
      }
      return { txid };
    },

    async sendAtomicTwoOutput(
      outputs: readonly [WalletSendOutput, WalletSendOutput],
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const provider = providerFactory();
      if (!provider || typeof provider.sendKaspaMulti !== "function") {
        throw new Error(
          "This version of KasWare does not expose atomic two output sending. Copy both outputs and send them in one Kaspa transaction, then paste your transaction ID.",
        );
      }
      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const reported = await readReportedNetwork(provider);
      for (const out of outputs) {
        assertWalletNetworkMatch({
          walletLabel: "KasWare",
          reportedNetwork: reported,
          address: out.address,
          expectedGatewayNetwork: expected,
        });
      }
      const mapped = outputs.map((out) => {
        const numericSompi = Number(out.sompi);
        if (out.sompi <= 0n || !Number.isSafeInteger(numericSompi)) {
          throw new Error("Payment amount is out of range for KasWare.");
        }
        return { address: out.address.trim(), amount: numericSompi };
      });
      const raw = await provider.sendKaspaMulti(mapped, {
        ...(options?.priorityFeeSompi !== undefined ? { priorityFee: Number(options.priorityFeeSompi) } : {}),
        ...(options?.payload ? { payload: options.payload } : {}),
      });
      const txid = txIdFromSendResult(raw);
      if (!txid) {
        throw new Error("KasWare did not return a valid transaction ID.");
      }
      return { txid };
    },

    async disconnect(): Promise<void> {
      const provider = providerFactory();
      if (provider && typeof provider.disconnect === "function") {
        await provider.disconnect();
      }
    },
  };
}
