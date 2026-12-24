/**
 * kUSDT Wallet adapter (window.kusdt) for direct kUSDT (KCC-20) settlement on Kaspa Testnet 10.
 * The documented provider API is EIP-1193 style: window.kusdt.request({ method, params }). A wallet that also exposes
 * a direct kusdt_send({ to, amount }) function is supported too. Testnet 10 only; refuses on Mainnet and on any
 * wallet network other than testnet-10. Amounts are 6 decimal base units as decimal strings.
 */
import { isKusdtTestnetNetwork, kusdtDecimalToUnits, kusdtSendAmount, normalizeKusdtTxid } from "../kusdt-checkout";

export const KUSDT_WALLET_LABEL = "kUSDT Wallet";

export type KusdtWalletErrorCode =
  | "kusdt_not_testnet"
  | "kusdt_wallet_missing"
  | "kusdt_wallet_network_mismatch"
  | "kusdt_wallet_network_unknown"
  | "kusdt_invalid_payment"
  | "kusdt_rejected"
  | "kusdt_unsupported"
  | "kusdt_locked"
  | "kusdt_no_txid"
  | "kusdt_wallet_error";

export class KusdtWalletError extends Error {
  constructor(
    readonly code: KusdtWalletErrorCode,
    message: string,
  ) {
    super(message);
    this.name = "KusdtWalletError";
  }
}

interface KusdtProvider {
  request?: (args: { method: string; params?: unknown }) => Promise<unknown>;
  kusdt_send?: (args: { to: string; amount: string }) => Promise<unknown>;
  kaspa_getNetwork?: () => Promise<unknown> | unknown;
  getNetwork?: () => Promise<unknown> | unknown;
}

type ProviderHost = { kusdt?: unknown };

function providerOf(host: unknown): KusdtProvider | null {
  if (!host || typeof host !== "object") return null;
  const p = (host as ProviderHost).kusdt;
  if (!p || typeof p !== "object") return null;
  const provider = p as KusdtProvider;
  return typeof provider.request === "function" || typeof provider.kusdt_send === "function" ? provider : null;
}

/** True when a kUSDT Wallet provider is injected in this browser. */
export function isKusdtWalletAvailable(host: unknown = typeof window === "undefined" ? undefined : window): boolean {
  return providerOf(host) !== null;
}

function errorCode(err: unknown): number | null {
  if (err && typeof err === "object" && typeof (err as { code?: unknown }).code === "number") return (err as { code: number }).code;
  return null;
}

function mapWalletError(err: unknown): KusdtWalletError {
  if (err instanceof KusdtWalletError) return err;
  const code = errorCode(err);
  if (code === 4001) return new KusdtWalletError("kusdt_rejected", "The kUSDT payment was cancelled in kUSDT Wallet. Nothing was sent.");
  if (code === 4200) return new KusdtWalletError("kusdt_unsupported", "This wallet does not support sending kUSDT. Send the exact amount from your wallet, then paste the transaction ID.");
  if (code === 4100) return new KusdtWalletError("kusdt_locked", "kUSDT Wallet is locked or has not connected this site. Unlock it and try again.");
  return new KusdtWalletError("kusdt_wallet_error", "kUSDT Wallet could not complete the payment. Try again, or send the exact amount from your wallet and paste the transaction ID.");
}

async function callProvider(provider: KusdtProvider, method: string, params?: unknown): Promise<unknown> {
  if (typeof provider.request === "function") return provider.request(params === undefined ? { method } : { method, params });
  if (method === "kusdt_send" && typeof provider.kusdt_send === "function") return provider.kusdt_send(params as { to: string; amount: string });
  throw new KusdtWalletError("kusdt_unsupported", "This wallet does not support sending kUSDT. Send the exact amount from your wallet, then paste the transaction ID.");
}

function txidFrom(result: unknown): string | null {
  if (typeof result === "string") return normalizeKusdtTxid(result);
  if (result && typeof result === "object") return normalizeKusdtTxid((result as { txid?: unknown }).txid);
  return null;
}

export interface KusdtSendInput {
  /** Merchant kaspatest: address. */
  to: string;
  /** Exact 6 decimal kUSDT amount, e.g. "29.000000". */
  amount: string;
  /** The site network (NEXT_PUBLIC_KASPA_NETWORK). Must be Testnet 10. */
  siteNetwork: unknown;
  host?: unknown;
}

/**
 * Ask kUSDT Wallet to send the exact kUSDT amount to the merchant. Returns the submitted { txid }.
 * Fails closed before contacting the wallet when the site is not Testnet 10, and refuses when the wallet reports
 * any network other than testnet-10.
 */
export async function sendKusdtWithWallet(input: KusdtSendInput): Promise<{ txid: string }> {
  if (!isKusdtTestnetNetwork(input.siteNetwork)) {
    throw new KusdtWalletError("kusdt_not_testnet", "Direct kUSDT settlement is available on Kaspa Testnet 10 only.");
  }
  const to = typeof input.to === "string" ? input.to.trim() : "";
  const units = kusdtDecimalToUnits(input.amount);
  const amount = units === null ? null : kusdtSendAmount(units);
  if (!/^kaspatest:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$/.test(to) || amount === null) {
    throw new KusdtWalletError("kusdt_invalid_payment", "The kUSDT payment details are not valid for Testnet 10.");
  }
  const provider = providerOf(input.host ?? (typeof window === "undefined" ? undefined : window));
  if (!provider) {
    throw new KusdtWalletError("kusdt_wallet_missing", "kUSDT Wallet was not found in this browser. Send the exact amount from your wallet, then paste the transaction ID.");
  }
  try {
    if (typeof provider.request === "function") {
      const network = await provider.request({ method: "kaspa_getNetwork" });
      if (network !== "testnet-10") {
        throw new KusdtWalletError("kusdt_wallet_network_mismatch", "kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
      }
      await provider.request({ method: "kaspa_requestAccounts" });
      const after = await provider.request({ method: "kaspa_getNetwork" });
      if (after !== "testnet-10") {
        throw new KusdtWalletError("kusdt_wallet_network_mismatch", "kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
      }
    }
    if (typeof provider.request !== "function") {
      // Fallback wallets that only expose kusdt_send must still prove they are on Testnet 10 before anything is sent.
      const getter = typeof provider.kaspa_getNetwork === "function" ? provider.kaspa_getNetwork : typeof provider.getNetwork === "function" ? provider.getNetwork : null;
      if (!getter) {
        throw new KusdtWalletError("kusdt_wallet_network_unknown", "kUSDT Wallet did not report its network, so nothing was sent. Send the exact amount from your wallet, then paste the transaction ID.");
      }
      const reported = await getter.call(provider);
      if (reported !== "testnet-10") {
        throw new KusdtWalletError("kusdt_wallet_network_mismatch", "kUSDT Wallet is not on Kaspa Testnet 10. Switch it to Testnet 10 and try again.");
      }
    }
    const result = await callProvider(provider, "kusdt_send", { to, amount });
    const txid = txidFrom(result);
    if (!txid) {
      throw new KusdtWalletError("kusdt_no_txid", "kUSDT Wallet did not return a transaction ID. If the payment was sent, paste the transaction ID below.");
    }
    return { txid };
  } catch (err) {
    throw mapWalletError(err);
  }
}
