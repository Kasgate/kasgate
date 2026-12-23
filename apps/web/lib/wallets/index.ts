import { createKaspaComAdapter, getKaspaComProvider, isAllowedKaspaComOrigin, KASPACOM_ALLOWED_ORIGINS, KASPACOM_CAPABILITIES, KASPACOM_WEB_WALLET_URL } from "./kaspacom";
import { createKaswareAdapter, KASWARE_CAPABILITIES } from "./kasware";
import { createKastleAdapter, getKastle, KASTLE_CAPABILITIES } from "./kastle";
import { createQrWalletAdapter, QR_SUPPORTED_WALLETS, QR_WALLET_CAPABILITIES } from "./qr";
import {
  assertWalletNetworkMatch,
  expectedAddressPrefixForNetwork,
  expectedWalletNetworkId,
  inferNetworkFromAddress,
  normalizeWalletNetwork,
  WalletNetworkMismatchError,
  type WalletAccount,
  type WalletAdapter,
  type WalletCapabilities,
  type WalletId,
  type WalletNetworkId,
  type WalletSendOptions,
  type WalletSendOutput,
} from "./types";

export {
  assertWalletNetworkMatch,
  createKaspaComAdapter,
  createKaswareAdapter,
  createKastleAdapter,
  createQrWalletAdapter,
  expectedAddressPrefixForNetwork,
  expectedWalletNetworkId,
  getKaspaComProvider,
  getKastle,
  inferNetworkFromAddress,
  isAllowedKaspaComOrigin,
  KASPACOM_ALLOWED_ORIGINS,
  KASPACOM_CAPABILITIES,
  KASPACOM_WEB_WALLET_URL,
  KASTLE_CAPABILITIES,
  KASWARE_CAPABILITIES,
  normalizeWalletNetwork,
  QR_SUPPORTED_WALLETS,
  QR_WALLET_CAPABILITIES,
  WalletNetworkMismatchError,
};

export type {
  WalletAccount,
  WalletAdapter,
  WalletCapabilities,
  WalletId,
  WalletNetworkId,
  WalletSendOptions,
  WalletSendOutput,
};

export const LAST_WALLET_STORAGE_KEY = "kasgate:last_wallet_id";

export const WALLET_ORDER: readonly WalletId[] = ["kasware", "kastle", "kaspacom", "qr"];

export function createWalletRegistry(): Record<WalletId, WalletAdapter> {
  return {
    kasware: createKaswareAdapter(),
    kastle: createKastleAdapter(),
    kaspacom: createKaspaComAdapter(),
    qr: createQrWalletAdapter(),
  };
}

export function getWalletAdapters(): WalletAdapter[] {
  const registry = createWalletRegistry();
  return WALLET_ORDER.map((id) => registry[id]);
}

export function getWalletAdapter(id: WalletId): WalletAdapter {
  return createWalletRegistry()[id];
}

export function detectWalletAvailability(): Record<WalletId, boolean> {
  const registry = createWalletRegistry();
  return {
    kasware: registry.kasware.isAvailable(),
    kastle: registry.kastle.isAvailable(),
    kaspacom: registry.kaspacom.isAvailable(),
    qr: registry.qr.isAvailable(),
  };
}

/** Reads the last-selected WalletId preference from localStorage (non-sensitive UI preference only). */
export function readLastWalletId(): WalletId | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(LAST_WALLET_STORAGE_KEY);
    if (raw === "kasware" || raw === "kastle" || raw === "kaspacom" || raw === "qr") {
      return raw;
    }
    return null;
  } catch {
    return null;
  }
}

/** Saves the last-selected WalletId preference to localStorage (never stores keys or signatures). */
export function saveLastWalletId(id: WalletId): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(LAST_WALLET_STORAGE_KEY, id);
  } catch {
    // Ignore storage quota or private browsing errors.
  }
}
