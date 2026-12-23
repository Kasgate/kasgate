import { KASPA_NETWORK } from "../config";
import { isPublicKey, isSignatureToken, txIdFromSendResult } from "../kasware";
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

export interface KastleProvider {
  connect?: () => Promise<boolean | string | string[] | { address?: string; publicKey?: string }>;
  requestAccounts?: () => Promise<string[]>;
  getAccount?: () => Promise<{ address?: string; publicKey?: string } | string | null>;
  getAccounts?: () => Promise<string[]>;
  getPublicKey?: () => Promise<string>;
  getNetwork?: () => Promise<string>;
  signMessage?: (message: string) => Promise<string | { signature?: string; publicKey?: string }>;
  sendKaspa?: (toAddress: string, sompi: number, options?: { priorityFee?: number; payload?: string }) => Promise<unknown>;
  signAndBroadcastTx?: (tx: unknown) => Promise<unknown>;
  disconnect?: () => Promise<void>;
}

declare global {
  interface Window {
    kastle?: KastleProvider;
  }
}

export function getKastle(): KastleProvider | null {
  if (typeof window === "undefined") return null;
  const provider = window.kastle;
  if (!provider || typeof provider !== "object") return null;
  if (
    typeof provider.connect === "function" ||
    typeof provider.requestAccounts === "function" ||
    typeof provider.sendKaspa === "function" ||
    typeof provider.signMessage === "function"
  ) {
    return provider;
  }
  return null;
}

export const KASTLE_CAPABILITIES: WalletCapabilities = {
  connect: true,
  signMessage: true,
  sendSingleOutput: true,
  sendMultiOutput: false,
  networkSwitch: false,
};

async function resolveKastleAccount(provider: KastleProvider): Promise<{ address: string | null; publicKey?: string }> {
  if (typeof provider.getAccount === "function") {
    const acct = await provider.getAccount();
    if (typeof acct === "string" && acct.trim()) return { address: acct.trim() };
    if (acct && typeof acct === "object" && typeof acct.address === "string" && acct.address.trim()) {
      const pk = typeof acct.publicKey === "string" && isPublicKey(acct.publicKey) ? acct.publicKey.trim() : undefined;
      return { address: acct.address.trim(), publicKey: pk };
    }
  }
  if (typeof provider.getAccounts === "function") {
    const list = await provider.getAccounts();
    if (Array.isArray(list) && typeof list[0] === "string" && list[0].trim()) {
      return { address: list[0].trim() };
    }
  }
  return { address: null };
}

export function createKastleAdapter(
  providerFactory: () => KastleProvider | null = getKastle,
): WalletAdapter {
  let cachedNetwork: string = KASPA_NETWORK;

  async function readReportedNetwork(provider: KastleProvider): Promise<unknown> {
    if (typeof provider.getNetwork !== "function") return undefined;
    try {
      return await provider.getNetwork();
    } catch {
      return undefined;
    }
  }

  return {
    id: "kastle",
    label: "Kastle",
    badgeHint: "Browser and mobile wallet",
    installUrl: "https://kastle.cc/",
    capabilities: KASTLE_CAPABILITIES,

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
      if (!provider) return null;
      const resolved = await resolveKastleAccount(provider);
      if (!resolved.address) return null;
      let publicKey = resolved.publicKey;
      if (!publicKey && typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }
      const network = normalizeWalletNetwork(await readReportedNetwork(provider));
      return { address: resolved.address, publicKey, network };
    },

    async connect(expectedGatewayNetwork: string): Promise<WalletAccount> {
      cachedNetwork = expectedGatewayNetwork;
      const provider = providerFactory();
      if (!provider) {
        throw new Error("Kastle wallet is not detected in this browser.");
      }

      const reportedBefore = await readReportedNetwork(provider);
      assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: reportedBefore,
        expectedGatewayNetwork,
      });

      let address: string | null = null;
      let publicKey: string | undefined;

      if (typeof provider.connect === "function") {
        const res = await provider.connect();
        if (res === false) {
          throw new Error("Kastle connection was declined.");
        }
        if (typeof res === "string" && res.trim()) {
          address = res.trim();
        } else if (Array.isArray(res) && typeof res[0] === "string" && res[0].trim()) {
          address = res[0].trim();
        } else if (res && typeof res === "object" && !Array.isArray(res) && typeof res.address === "string" && res.address.trim()) {
          address = res.address.trim();
          if (typeof res.publicKey === "string" && isPublicKey(res.publicKey)) {
            publicKey = res.publicKey.trim();
          }
        }
      } else if (typeof provider.requestAccounts === "function") {
        const list = await provider.requestAccounts();
        address = list?.[0]?.trim() ?? null;
      }

      if (!address) {
        const resolved = await resolveKastleAccount(provider);
        address = resolved.address;
        publicKey = publicKey ?? resolved.publicKey;
      }
      if (!address) {
        throw new Error("Kastle returned no Kaspa account.");
      }

      if (!publicKey && typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }

      const reportedAfter = await readReportedNetwork(provider);
      const network = assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: reportedAfter ?? reportedBefore,
        address,
        expectedGatewayNetwork,
      });

      return { address, publicKey, network };
    },

    async signMessage(
      message: string,
      expectedGatewayNetwork: string = cachedNetwork,
    ): Promise<{ signature: string; publicKey?: string }> {
      const provider = providerFactory();
      if (!provider || typeof provider.signMessage !== "function") {
        throw new Error("Kastle message signing is not available in this browser.");
      }

      const reported = await readReportedNetwork(provider);
      const resolved = await resolveKastleAccount(provider);
      assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: reported,
        address: resolved.address,
        expectedGatewayNetwork,
      });

      const result = await provider.signMessage(message);
      let signature = "";
      let publicKey = resolved.publicKey;

      if (typeof result === "string") {
        signature = result.trim();
      } else if (result && typeof result === "object") {
        if (typeof result.signature === "string") signature = result.signature.trim();
        if (typeof result.publicKey === "string" && isPublicKey(result.publicKey)) {
          publicKey = result.publicKey.trim();
        }
      }

      if (!isSignatureToken(signature)) {
        throw new Error("Kastle returned an unexpected signature format.");
      }

      if (!publicKey && typeof provider.getPublicKey === "function") {
        try {
          const pk = (await provider.getPublicKey())?.trim();
          if (pk && isPublicKey(pk)) publicKey = pk;
        } catch {
          // Optional publicKey lookup.
        }
      }

      return { signature, publicKey };
    },

    async sendKaspa(
      toAddress: string,
      sompi: bigint,
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const provider = providerFactory();
      if (!provider || typeof provider.sendKaspa !== "function") {
        throw new Error("Kastle payment sending is not available in this browser.");
      }

      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const reported = await readReportedNetwork(provider);
      assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: reported,
        address: toAddress,
        expectedGatewayNetwork: expected,
      });

      const numericSompi = Number(sompi);
      if (sompi <= 0n || !Number.isSafeInteger(numericSompi)) {
        throw new Error("Payment amount is out of range for Kastle.");
      }

      if (typeof provider.connect === "function") {
        await provider.connect();
      } else if (typeof provider.requestAccounts === "function") {
        await provider.requestAccounts();
      }

      const resolved = await resolveKastleAccount(provider);
      assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: await readReportedNetwork(provider),
        address: resolved.address,
        expectedGatewayNetwork: expected,
      });

      const raw = await provider.sendKaspa(toAddress.trim(), numericSompi, {
        ...(options?.priorityFeeSompi !== undefined ? { priorityFee: Number(options.priorityFeeSompi) } : {}),
        ...(options?.payload ? { payload: options.payload } : {}),
      });
      const txid = txIdFromSendResult(raw);
      if (!txid) {
        throw new Error("Kastle did not return a valid transaction ID.");
      }
      return { txid };
    },

    async sendAtomicTwoOutput(
      outputs: readonly [WalletSendOutput, WalletSendOutput],
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const provider = providerFactory();
      if (!provider || typeof provider.signAndBroadcastTx !== "function") {
        throw new Error(
          "This version of Kastle does not expose atomic two output sending. Copy both outputs and send them in one Kaspa transaction, then paste your transaction ID.",
        );
      }
      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const reported = await readReportedNetwork(provider);
      for (const out of outputs) {
        assertWalletNetworkMatch({
          walletLabel: "Kastle",
          reportedNetwork: reported,
          address: out.address,
          expectedGatewayNetwork: expected,
        });
      }
      const raw = await provider.signAndBroadcastTx({
        outputs: outputs.map((o) => ({ address: o.address.trim(), sompi: o.sompi.toString() })),
        ...(options?.payload ? { payload: options.payload } : {}),
      });
      const txid = txIdFromSendResult(raw);
      if (!txid) {
        throw new Error("Kastle did not return a valid transaction ID.");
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
