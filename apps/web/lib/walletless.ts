import { ApiError } from "./api-client";
import { shortAddress } from "./format";
import type { MerchantRead, PayoutMode, PayoutProfileRead, SettlementAssetSlug } from "./types";

export interface SettlementAssetOption {
  slug: SettlementAssetSlug;
  symbol: "USDC" | "USDT";
  chain: string;
  label: string;
  placeholder: string;
  walletHint: string;
}

export const SETTLEMENT_ASSET_OPTIONS: readonly SettlementAssetOption[] = [
  {
    slug: "usdc:base",
    symbol: "USDC",
    chain: "Base",
    label: "USDC on Base",
    placeholder: "0x...",
    walletHint: "Coinbase, MetaMask, or any Base-compatible wallet",
  },
  {
    slug: "usdt:base",
    symbol: "USDT",
    chain: "Base",
    label: "USDT on Base",
    placeholder: "0x...",
    walletHint: "Coinbase, MetaMask, or any Base-compatible wallet",
  },
  {
    slug: "usdt:bnb",
    symbol: "USDT",
    chain: "BNB Chain",
    label: "USDT on BNB Chain",
    placeholder: "0x...",
    walletHint: "MetaMask, Trust Wallet, or any BNB Chain wallet",
  },
  {
    slug: "usdt:solana",
    symbol: "USDT",
    chain: "Solana",
    label: "USDT on Solana",
    placeholder: "Solana address...",
    walletHint: "Phantom, Solflare, or Coinbase Solana wallet",
  },
] as const;

export function formatSettlementAssetLabel(slug: SettlementAssetSlug | null | undefined): string {
  const match = SETTLEMENT_ASSET_OPTIONS.find((item) => item.slug === slug);
  return match ? match.label : "USDC / USDT";
}

export function isMerchantPayoutConfigured(
  merchant: Pick<MerchantRead, "kaspa_address" | "payout_configured" | "payout_profile"> | null | undefined,
): boolean {
  if (!merchant) return false;
  if (merchant.payout_configured === true) return true;
  if (typeof merchant.kaspa_address === "string" && merchant.kaspa_address.trim().length > 0) return true;
  if (merchant.payout_profile?.settlement_address && merchant.payout_profile.settlement_address.trim().length > 0) {
    return true;
  }
  return false;
}

/**
 * Null-safe payout summary for the dashboard header and onboarding banner.
 * Returns null when the merchant has not configured any payout destination yet.
 */
export function formatPayoutHeaderSummary(
  merchant: Pick<MerchantRead, "kaspa_address" | "payout_profile"> | null | undefined,
): string | null {
  if (!merchant) return null;
  const profile = merchant.payout_profile ?? null;
  if (profile?.payout_mode === "stablecoin" && profile.settlement_address) {
    return `${formatSettlementAssetLabel(profile.settlement_asset)} -> ${shortAddress(profile.settlement_address)}`;
  }
  if (merchant.kaspa_address) {
    return `payouts -> ${shortAddress(merchant.kaspa_address)}`;
  }
  if (profile?.settlement_address) {
    return `${formatSettlementAssetLabel(profile.settlement_asset)} -> ${shortAddress(profile.settlement_address)}`;
  }
  return null;
}

export interface PayoutChangeCheckInput {
  payoutConfigured?: boolean;
  currentKaspaAddress: string | null | undefined;
  currentProfile: PayoutProfileRead | null | undefined;
  nextMode: PayoutMode;
  nextKaspaAddress?: string | null;
  nextSettlementAsset?: SettlementAssetSlug | null;
  nextSettlementAddress?: string | null;
}

/**
 * Mirrors the gateway's exact step-up requirement:
 * whenever a merchant already has payout_configured === true (either a Kaspa address or a stablecoin
 * settlement_address configured), ANY payout mutation (adding a second rail, switching payout_mode,
 * or changing an address) requires a fresh single-use step_up_token.
 * ONLY an unconfigured merchant (payout_configured === false) can save their initial payout without step-up.
 */
export function requiresStepUpForPayoutChange(input: PayoutChangeCheckInput): boolean {
  if (input.payoutConfigured === true) return true;
  if (typeof input.currentKaspaAddress === "string" && input.currentKaspaAddress.trim().length > 0) return true;
  if (
    typeof input.currentProfile?.settlement_address === "string" &&
    input.currentProfile.settlement_address.trim().length > 0
  ) {
    return true;
  }
  return false;
}

export type Payout409Kind = "payout_not_configured" | "kaspa_payout_required";

export interface Payout409Info {
  kind: Payout409Kind;
  title: string;
  message: string;
  ctaLabel: string;
}

/** Detects gateway 409 walletless payout prerequisite errors for clean inline prompts. */
export function classifyPayout409Error(error: unknown): Payout409Info | null {
  const rec = error && typeof error === "object" ? (error as { status?: unknown; code?: unknown }) : null;
  const status = error instanceof ApiError ? error.status : typeof rec?.status === "number" ? rec.status : null;
  const code = error instanceof ApiError ? error.code : typeof rec?.code === "string" ? rec.code : undefined;
  if (status !== 409) return null;
  if (code === "payout_not_configured") {
    return {
      kind: "payout_not_configured",
      title: "Add a payout destination first",
      message:
        "Before activating a Pay Link or taking an in-person POS sale, tell KasGate where to send your funds (USDC, USDT, or KAS).",
      ctaLabel: "Set up payouts",
    };
  }
  if (code === "kaspa_payout_required") {
    return {
      kind: "kaspa_payout_required",
      title: "Kaspa payout address required",
      message:
        "This feature settles directly in KAS on Kaspa Layer 1. Link a Kaspa wallet address in Payout Setup to continue.",
      ctaLabel: "Link Kaspa wallet",
    };
  }
  return null;
}

export const NEW_MERCHANT_KEY_STORAGE_KEY = "kasgate_new_merchant_api_key_v1";

export function stashOneTimeApiKey(apiKey: string): void {
  if (typeof window === "undefined" || !apiKey) return;
  try {
    window.sessionStorage.setItem(NEW_MERCHANT_KEY_STORAGE_KEY, apiKey);
  } catch {
    /* ignore storage errors */
  }
}

export function consumeOneTimeApiKey(): string | null {
  if (typeof window === "undefined") return null;
  try {
    const value = window.sessionStorage.getItem(NEW_MERCHANT_KEY_STORAGE_KEY);
    if (value) window.sessionStorage.removeItem(NEW_MERCHANT_KEY_STORAGE_KEY);
    return value || null;
  } catch {
    return null;
  }
}
