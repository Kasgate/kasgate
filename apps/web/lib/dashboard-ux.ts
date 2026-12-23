import { IS_TESTNET, TESTNET_EXPLORER_URL } from "./config";
import { sessionSignedReceiptHref } from "./pay-links";
import type { PayOrder, PayOrdersSummary } from "./pay-ops";
import type { MerchantAnalytics } from "./types";

const MAINNET_EXPLORER_URL = "https://explorer.kaspa.org";
const TXID_RE = /^[0-9a-fA-F]{64}$/;

export type DashboardTab = "store" | "developers";

export interface OnboardingChecklistInput {
  kaspaAddress: string | null | undefined;
  payLinks: readonly { slug: string; status?: string | null }[];
  posPins: readonly { id?: string; is_active?: boolean; revoked_at?: string | null }[];
  confirmedPaymentCount: number;
  isTestnet?: boolean;
}

export interface OnboardingStep {
  id: "payout-wallet" | "first-link-or-pin" | "test-payment";
  stepNumber: 1 | 2 | 3;
  title: string;
  description: string;
  done: boolean;
  actionLabel: string;
  targetHash?: string;
  actionHref?: string;
}

export interface OnboardingChecklistState {
  steps: readonly OnboardingStep[];
  completedCount: number;
  totalCount: number;
  allDone: boolean;
}

export interface SalesSummary {
  confirmedPayments: number;
  totalUsd: number;
  totalKas: number;
  totalUsdFormatted: string;
  totalKasFormatted: string;
}

/**
 * Network-aware Kaspa transaction explorer URL.
 * Mainnet links to explorer.kaspa.org; testnet-10 reuses TESTNET_EXPLORER_URL from lib/config.ts.
 * Returns null when txid is missing or not a valid 64-hex hash.
 */
export function kaspaTxExplorerUrl(
  txid: string | null | undefined,
  isTestnet: boolean = IS_TESTNET,
): string | null {
  if (typeof txid !== "string") return null;
  const trimmed = txid.trim();
  if (!TXID_RE.test(trimmed)) return null;
  const base = isTestnet ? TESTNET_EXPLORER_URL : MAINNET_EXPLORER_URL;
  return base.replace(/\/+$/, "") + "/txs/" + encodeURIComponent(trimmed.toLowerCase());
}

/**
 * Maps a URL hash fragment to its parent dashboard tab.
 * #dash-pay and all store/payment anchors activate Store / Payments.
 */
export function resolveDashboardTabForHash(hash: string | null | undefined): DashboardTab {
  const normalized = (hash ?? "").trim().toLowerCase().replace(/^#/, "");
  if (
    normalized === "dash-developers" ||
    normalized === "dash-api-keys" ||
    normalized === "dash-endpoints" ||
    normalized === "dash-settlements" ||
    normalized === "dash-channels" ||
    normalized === "dash-integrations"
  ) {
    return "developers";
  }
  return "store";
}

/**
 * Derives the 3-step first-run onboarding checklist strictly from real fetched merchant state.
 */
export function deriveOnboardingChecklist(input: OnboardingChecklistInput): OnboardingChecklistState {
  const hasPayoutWallet = typeof input.kaspaAddress === "string" && input.kaspaAddress.trim().length > 0;
  const activePosPins = input.posPins.filter((pin) => pin && pin.revoked_at == null && pin.is_active !== false);
  const hasLinkOrPin = input.payLinks.length > 0 || activePosPins.length > 0;
  const hasConfirmedPayment = Number.isFinite(input.confirmedPaymentCount) && input.confirmedPaymentCount > 0;

  const firstActiveLink = input.payLinks.find((link) => link.status === "active") ?? input.payLinks[0] ?? null;
  const testHref = firstActiveLink
    ? "/pay/" + encodeURIComponent(firstActiveLink.slug)
    : input.isTestnet
      ? "/pay#pay-store"
      : "/pos";
  const testLabel = firstActiveLink
    ? "Open live Pay Link"
    : input.isTestnet
      ? "Open Testnet sandbox"
      : "Open POS register";

  const steps: OnboardingStep[] = [
    {
      id: "payout-wallet",
      stepNumber: 1,
      title: "Add payout wallet",
      description: "Confirm the Kaspa or stablecoin address where your store payouts settle.",
      done: hasPayoutWallet,
      actionLabel: hasPayoutWallet ? "Review payout settings" : "Set payout wallet",
      targetHash: "#dash-payout",
    },
    {
      id: "first-link-or-pin",
      stepNumber: 2,
      title: "Create first Pay Link or POS PIN",
      description: "Create a hosted checkout link for invoices or add a staff PIN for in-person sales.",
      done: hasLinkOrPin,
      actionLabel: hasLinkOrPin ? "Manage Pay Links & POS" : "Create Pay Link or POS PIN",
      targetHash: "#dash-pay",
    },
    {
      id: "test-payment",
      stepNumber: 3,
      title: "Run a test payment",
      description: "Complete a checkout to verify instant on-chain confirmation and your signed receipt.",
      done: hasConfirmedPayment,
      actionLabel: testLabel,
      actionHref: testHref,
    },
  ];

  const completedCount = steps.filter((s) => s.done).length;
  return {
    steps,
    completedCount,
    totalCount: steps.length,
    allDone: completedCount === steps.length,
  };
}

function parseFiniteNonNeg(value: unknown): number {
  if (typeof value === "number") return Number.isFinite(value) && value > 0 ? value : 0;
  if (typeof value === "string") {
    const n = Number(value.trim());
    return Number.isFinite(n) && n > 0 ? n : 0;
  }
  return 0;
}

function sompiStringToKas(sompi: string | null | undefined): number {
  if (typeof sompi !== "string" || !/^\d+$/.test(sompi.trim())) return 0;
  const n = Number(sompi.trim());
  return Number.isFinite(n) && n > 0 ? n / 1e8 : 0;
}

/**
 * Counts confirmed KasGate Pay orders from real PayOrdersSummary reconciliation buckets.
 */
export function countConfirmedPayOrders(summary: PayOrdersSummary | null | undefined): number {
  if (!summary) return 0;
  const buckets = summary.by_reconciliation_status;
  if (buckets && typeof buckets === "object") {
    return (
      parseFiniteNonNeg(buckets.kas_confirmed) +
      parseFiniteNonNeg(buckets.stablecoin_settled) +
      parseFiniteNonNeg(buckets.reconciled)
    );
  }
  return 0;
}

export function formatKasSummary(kas: number): string {
  if (!Number.isFinite(kas) || kas <= 0) return "0 KAS";
  if (kas >= 100) return kas.toFixed(2).replace(/\.?0+$/, "") + " KAS";
  return kas.toFixed(4).replace(/\.?0+$/, "") + " KAS";
}

export function formatUsdSummary(usd: number): string {
  const safe = Number.isFinite(usd) && usd > 0 ? usd : 0;
  return "$" + safe.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/**
 * Computes store USD/KAS sales summary strictly from real fetched dashboard responses.
 * Returns zeroed values honestly when no sales exist yet.
 */
export function computeSalesSummary(input: {
  payOrdersSummary?: PayOrdersSummary | null;
  analytics?: MerchantAnalytics | null;
}): SalesSummary {
  const confirmedPay = countConfirmedPayOrders(input.payOrdersSummary);
  const confirmedApi = parseFiniteNonNeg(input.analytics?.total_calls);
  const confirmedPayments = confirmedPay + confirmedApi;

  const payUsd = parseFiniteNonNeg(input.payOrdersSummary?.gross_usd);
  const apiUsd = parseFiniteNonNeg(input.analytics?.usd_value);
  const totalUsd = payUsd + apiUsd;

  const payKas = parseFiniteNonNeg(input.payOrdersSummary?.net_settlement_kas);
  const apiKas = sompiStringToKas(input.analytics?.merchant_sompi);
  const totalKas = payKas + apiKas;

  return {
    confirmedPayments,
    totalUsd,
    totalKas,
    totalUsdFormatted: formatUsdSummary(totalUsd),
    totalKasFormatted: formatKasSummary(totalKas),
  };
}

/**
 * Strictly gated signed receipt path for a PayOrder row.
 * Returns null when the order has no signed receipt or no valid 64-hex KAS txid.
 */
export function payOrderSignedReceiptHref(order: PayOrder | null | undefined): string | null {
  if (!order) return null;
  const receiptCandidate =
    "receipt" in order
      ? (order.receipt as Record<string, unknown> | string | null)
      : (order.itemized_receipt as Record<string, unknown> | null | undefined);
  return sessionSignedReceiptHref({
    receipt: receiptCandidate ?? null,
    txid: null,
    kas_tx_id: order.kas_tx_id ?? null,
  });
}
