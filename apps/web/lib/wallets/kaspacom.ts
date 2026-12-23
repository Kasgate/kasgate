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

/** Explicit HTTPS origin allowlist for KaspaCom web wallet postMessage bridge (never "*"). */
export const KASPACOM_ALLOWED_ORIGINS: readonly string[] = [
  "https://wallet.kaspa.com",
  "https://kaspa.com",
];

export const KASPACOM_WEB_WALLET_URL = "https://wallet.kaspa.com";

export interface KaspaComProvider {
  connect?: () => Promise<{ address?: string; publicKey?: string; network?: string } | string | string[]>;
  requestAccounts?: () => Promise<string[]>;
  getAccount?: () => Promise<{ address?: string; publicKey?: string; network?: string } | string | null>;
  getAccounts?: () => Promise<string[]>;
  getPublicKey?: () => Promise<string>;
  getNetwork?: () => Promise<string>;
  signMessage?: (message: string) => Promise<string | { signature?: string; publicKey?: string }>;
  sendKaspa?: (toAddress: string, sompi: number, options?: { priorityFee?: number; payload?: string }) => Promise<unknown>;
  sendTransaction?: (payload: {
    outputs: { address: string; amount: string }[];
    payload?: string;
  }) => Promise<unknown>;
  disconnect?: () => Promise<void>;
}

declare global {
  interface Window {
    kaspacom?: KaspaComProvider;
    kaspaCom?: KaspaComProvider;
  }
}

export function isAllowedKaspaComOrigin(origin: string): boolean {
  return KASPACOM_ALLOWED_ORIGINS.includes(origin);
}

export function getKaspaComProvider(): KaspaComProvider | null {
  if (typeof window === "undefined") return null;
  const provider = window.kaspacom ?? window.kaspaCom;
  if (!provider || typeof provider !== "object") return null;
  if (
    typeof provider.connect === "function" ||
    typeof provider.requestAccounts === "function" ||
    typeof provider.signMessage === "function" ||
    typeof provider.sendKaspa === "function"
  ) {
    return provider;
  }
  return null;
}

export const KASPACOM_CAPABILITIES: WalletCapabilities = {
  connect: true,
  signMessage: true,
  sendSingleOutput: true,
  sendMultiOutput: true,
  networkSwitch: false,
};

function generateBridgeNonce(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return Math.random().toString(36).slice(2) + Date.now().toString(36);
}

interface BridgeResponse {
  nonce?: string;
  error?: string;
  result?: unknown;
}

/**
 * Origin-pinned popup/postMessage bridge for KaspaCom web wallet.
 * Rejects any message whose event.origin is not in KASPACOM_ALLOWED_ORIGINS or whose nonce mismatches.
 */
async function callKaspaComPopupBridge(
  method: string,
  params: Record<string, unknown>,
  timeoutMs = 90_000,
): Promise<unknown> {
  if (typeof window === "undefined") {
    throw new Error("KaspaCom web wallet requires a browser window.");
  }
  const nonce = generateBridgeNonce();
  const targetOrigin = KASPACOM_ALLOWED_ORIGINS[0]!;
  const popup = window.open(
    `${KASPACOM_WEB_WALLET_URL}/connect?method=${encodeURIComponent(method)}&nonce=${encodeURIComponent(nonce)}`,
    "kasgate-kaspacom-wallet",
    "popup=yes,width=440,height=680,noopener=no",
  );
  if (!popup) {
    throw new Error(
      "Popup blocked by your browser. Allow popups for KaspaCom or choose Pay via QR instead.",
    );
  }

  return new Promise((resolve, reject) => {
    let settled = false;
    const cleanup = () => {
      window.removeEventListener("message", onMessage);
      window.clearTimeout(timer);
      window.clearInterval(closedPoll);
      try {
        if (!popup.closed) popup.close();
      } catch {
        // Ignore cross-origin close restrictions.
      }
    };

    const fail = (message: string) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(message));
    };

    const onMessage = (event: MessageEvent) => {
      if (!isAllowedKaspaComOrigin(event.origin)) return;
      const data = event.data as BridgeResponse | null;
      if (!data || typeof data !== "object" || data.nonce !== nonce) return;
      if (settled) return;
      settled = true;
      cleanup();
      if (typeof data.error === "string" && data.error) {
        reject(new Error(data.error));
      } else {
        resolve(data.result);
      }
    };

    const timer = window.setTimeout(() => {
      fail("KaspaCom web wallet timed out. Try again or choose Pay via QR instead.");
    }, timeoutMs);

    const closedPoll = window.setInterval(() => {
      if (popup.closed) {
        fail("KaspaCom web wallet window was closed before completing the request.");
      }
    }, 500);

    window.addEventListener("message", onMessage);
    try {
      popup.postMessage({ type: "kasgate:kaspacom:request", nonce, method, params }, targetOrigin);
    } catch {
      // Popup may still be loading and read query params.
    }
  });
}

export function createKaspaComAdapter(
  providerFactory: () => KaspaComProvider | null = getKaspaComProvider,
): WalletAdapter {
  let cachedNetwork: string = KASPA_NETWORK;

  async function readReportedNetwork(provider: KaspaComProvider): Promise<unknown> {
    if (typeof provider.getNetwork !== "function") return undefined;
    try {
      return await provider.getNetwork();
    } catch {
      return undefined;
    }
  }

  return {
    id: "kaspacom",
    label: "KaspaCom",
    badgeHint: "Web wallet",
    installUrl: KASPACOM_WEB_WALLET_URL,
    capabilities: KASPACOM_CAPABILITIES,

    isAvailable(): boolean {
      return providerFactory() !== null || typeof window !== "undefined";
    },

    async getNetwork(): Promise<WalletNetworkId> {
      const provider = providerFactory();
      if (!provider) return "unknown";
      return normalizeWalletNetwork(await readReportedNetwork(provider));
    },

    async getAccount(): Promise<WalletAccount | null> {
      const provider = providerFactory();
      if (!provider) return null;
      if (typeof provider.getAccount === "function") {
        const acct = await provider.getAccount();
        if (typeof acct === "string" && acct.trim()) {
          return { address: acct.trim(), network: normalizeWalletNetwork(await readReportedNetwork(provider)) };
        }
        if (acct && typeof acct === "object" && typeof acct.address === "string" && acct.address.trim()) {
          const pk = typeof acct.publicKey === "string" && isPublicKey(acct.publicKey) ? acct.publicKey.trim() : undefined;
          const net = normalizeWalletNetwork(acct.network ?? (await readReportedNetwork(provider)));
          return { address: acct.address.trim(), publicKey: pk, network: net };
        }
      }
      if (typeof provider.getAccounts === "function") {
        const list = await provider.getAccounts();
        if (list?.[0]?.trim()) {
          return { address: list[0].trim(), network: normalizeWalletNetwork(await readReportedNetwork(provider)) };
        }
      }
      return null;
    },

    async connect(expectedGatewayNetwork: string): Promise<WalletAccount> {
      cachedNetwork = expectedGatewayNetwork;
      const provider = providerFactory();
      if (provider) {
        const reportedBefore = await readReportedNetwork(provider);
        assertWalletNetworkMatch({
          walletLabel: "KaspaCom",
          reportedNetwork: reportedBefore,
          expectedGatewayNetwork,
        });

        let address: string | null = null;
        let publicKey: string | undefined;
        let reportedFromConnect: unknown = undefined;

        if (typeof provider.connect === "function") {
          const res = await provider.connect();
          if (typeof res === "string" && res.trim()) {
            address = res.trim();
          } else if (Array.isArray(res) && typeof res[0] === "string" && res[0].trim()) {
            address = res[0].trim();
          } else if (res && typeof res === "object" && !Array.isArray(res)) {
            if (typeof res.address === "string" && res.address.trim()) address = res.address.trim();
            if (typeof res.publicKey === "string" && isPublicKey(res.publicKey)) publicKey = res.publicKey.trim();
            reportedFromConnect = res.network;
          }
        } else if (typeof provider.requestAccounts === "function") {
          const list = await provider.requestAccounts();
          address = list?.[0]?.trim() ?? null;
        }

        if (!address) {
          throw new Error("KaspaCom returned no Kaspa account.");
        }

        const reportedAfter = reportedFromConnect ?? (await readReportedNetwork(provider)) ?? reportedBefore;
        const network = assertWalletNetworkMatch({
          walletLabel: "KaspaCom",
          reportedNetwork: reportedAfter,
          address,
          expectedGatewayNetwork,
        });

        if (!publicKey && typeof provider.getPublicKey === "function") {
          try {
            const pk = (await provider.getPublicKey())?.trim();
            if (pk && isPublicKey(pk)) publicKey = pk;
          } catch {
            // Optional publicKey lookup.
          }
        }

        return { address, publicKey, network };
      }

      const raw = (await callKaspaComPopupBridge("connect", { expectedGatewayNetwork })) as
        | { address?: string; publicKey?: string; network?: string }
        | null;
      const address = typeof raw?.address === "string" ? raw.address.trim() : "";
      if (!address) {
        throw new Error("KaspaCom web wallet returned no Kaspa account.");
      }
      const network = assertWalletNetworkMatch({
        walletLabel: "KaspaCom",
        reportedNetwork: raw?.network,
        address,
        expectedGatewayNetwork,
      });
      const publicKey = typeof raw?.publicKey === "string" && isPublicKey(raw.publicKey) ? raw.publicKey.trim() : undefined;
      return { address, publicKey, network };
    },

    async signMessage(
      message: string,
      expectedGatewayNetwork: string = cachedNetwork,
    ): Promise<{ signature: string; publicKey?: string }> {
      const provider = providerFactory();
      if (provider && typeof provider.signMessage === "function") {
        const reported = await readReportedNetwork(provider);
        const acct = await this.getAccount();
        assertWalletNetworkMatch({
          walletLabel: "KaspaCom",
          reportedNetwork: reported,
          address: acct?.address ?? null,
          expectedGatewayNetwork,
        });
        const res = await provider.signMessage(message);
        const signature = typeof res === "string" ? res.trim() : typeof res?.signature === "string" ? res.signature.trim() : "";
        const publicKey =
          typeof res === "object" && res && typeof res.publicKey === "string" && isPublicKey(res.publicKey)
            ? res.publicKey.trim()
            : acct?.publicKey;
        if (!isSignatureToken(signature)) {
          throw new Error("KaspaCom returned an unexpected signature format.");
        }
        return { signature, publicKey };
      }

      const raw = (await callKaspaComPopupBridge("signMessage", { message, expectedGatewayNetwork })) as
        | { signature?: string; publicKey?: string; network?: string; address?: string }
        | null;
      assertWalletNetworkMatch({
        walletLabel: "KaspaCom",
        reportedNetwork: raw?.network,
        address: raw?.address ?? null,
        expectedGatewayNetwork,
      });
      const signature = typeof raw?.signature === "string" ? raw.signature.trim() : "";
      if (!isSignatureToken(signature)) {
        throw new Error("KaspaCom web wallet returned an unexpected signature format.");
      }
      const publicKey = typeof raw?.publicKey === "string" && isPublicKey(raw.publicKey) ? raw.publicKey.trim() : undefined;
      return { signature, publicKey };
    },

    async sendKaspa(
      toAddress: string,
      sompi: bigint,
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const provider = providerFactory();
      if (provider && typeof provider.sendKaspa === "function") {
        assertWalletNetworkMatch({
          walletLabel: "KaspaCom",
          reportedNetwork: await readReportedNetwork(provider),
          address: toAddress,
          expectedGatewayNetwork: expected,
        });
        const numericSompi = Number(sompi);
        if (sompi <= 0n || !Number.isSafeInteger(numericSompi)) {
          throw new Error("Payment amount is out of range for KaspaCom.");
        }
        const raw = await provider.sendKaspa(toAddress.trim(), numericSompi, {
          ...(options?.priorityFeeSompi !== undefined ? { priorityFee: Number(options.priorityFeeSompi) } : {}),
          ...(options?.payload ? { payload: options.payload } : {}),
        });
        const txid = txIdFromSendResult(raw);
        if (!txid) throw new Error("KaspaCom did not return a valid transaction ID.");
        return { txid };
      }

      assertWalletNetworkMatch({
        walletLabel: "KaspaCom",
        address: toAddress,
        expectedGatewayNetwork: expected,
      });
      const raw = await callKaspaComPopupBridge("sendKaspa", {
        toAddress: toAddress.trim(),
        sompi: sompi.toString(),
        expectedGatewayNetwork: expected,
        ...(options?.payload ? { payload: options.payload } : {}),
      });
      const txid = txIdFromSendResult(raw);
      if (!txid) throw new Error("KaspaCom web wallet did not return a valid transaction ID.");
      return { txid };
    },

    async sendAtomicTwoOutput(
      outputs: readonly [WalletSendOutput, WalletSendOutput],
      options?: WalletSendOptions & { expectedGatewayNetwork?: string },
    ): Promise<{ txid: string }> {
      const expected = options?.expectedGatewayNetwork ?? cachedNetwork;
      const provider = providerFactory();
      const reported = provider ? await readReportedNetwork(provider) : undefined;
      for (const out of outputs) {
        assertWalletNetworkMatch({
          walletLabel: "KaspaCom",
          reportedNetwork: reported,
          address: out.address,
          expectedGatewayNetwork: expected,
        });
      }

      const payload = {
        outputs: outputs.map((o) => ({ address: o.address.trim(), amount: o.sompi.toString() })),
        ...(options?.payload ? { payload: options.payload } : {}),
      };

      const raw =
        provider && typeof provider.sendTransaction === "function"
          ? await provider.sendTransaction(payload)
          : await callKaspaComPopupBridge("sendTransaction", { ...payload, expectedGatewayNetwork: expected });
      const txid = txIdFromSendResult(raw);
      if (!txid) throw new Error("KaspaCom did not return a valid transaction ID.");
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
