import { IS_TESTNET, TESTNET_EXPLORER_URL } from "./config";
import { exactKasToSompi, formatExactKas, parseSompi } from "./exact-kas";
import { sessionSignedReceiptHref } from "./pay-links";
import type { PayOrder, PayOrdersSummary } from "./pay-ops";
import type { MerchantAnalytics } from "./types";

const MAINNET_EXPLORER_URL = "https://explorer.kaspa.org";
const TXID_RE = /^[0-9a-fA-F]{64}$/;

export type DashboardTab = "store" | "developers";

export interface OnboardingChecklistInput {
  kaspaAddress: string | null | undefined;
  payoutConfigured?: boolean;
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

export interface DashboardTabQuery {
  tab: DashboardTab;
  /** Element id to scroll into view once dashboard data has loaded, or null when the tab itself is the target. */
  sectionId: string | null;
}

/**
 * Maps a ?tab= query value to its dashboard tab and optional section.
 * ?tab=developers opens Developers directly; ?tab=agent-budgets and ?tab=l1-webhooks open Developers
 * and scroll to that section; ?tab=showcase opens Store / Payments and scrolls to the showcase.
 * Returns null for a missing or unknown value so existing hash based behavior is left unchanged.
 */
export function resolveDashboardTabForQuery(tab: string | null | undefined): DashboardTabQuery | null {
  switch ((tab ?? "").trim()) {
    case "developers":
      return { tab: "developers", sectionId: null };
    case "agent-budgets":
      return { tab: "developers", sectionId: "dash-agent-budgets" };
    case "l1-webhooks":
      return { tab: "developers", sectionId: "dash-l1-webhooks" };
    case "showcase":
      return { tab: "store", sectionId: "dash-showcase" };
    default:
      return null;
  }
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
    normalized === "dash-integrations" ||
    normalized === "dash-l1-webhooks" ||
    normalized === "dash-agent-budgets"
  ) {
    return "developers";
  }
  return "store";
}

/**
 * Derives the 3-step first-run onboarding checklist strictly from real fetched merchant state.
 */
export function deriveOnboardingChecklist(input: OnboardingChecklistInput): OnboardingChecklistState {
  const hasPayoutWallet =
    input.payoutConfigured === true ||
    (typeof input.kaspaAddress === "string" && input.kaspaAddress.trim().length > 0);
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

function summarySompi(kas: unknown): bigint {
  if (typeof kas !== "string" && typeof kas !== "number") return 0n;
  const sompi = exactKasToSompi(kas);
  return sompi !== null && sompi > 0n ? sompi : 0n;
}

export function formatKasSummary(kas: number): string {
  return formatExactKas(summarySompi(kas)) + " KAS";
}

export function formatUsdSummary(usd: number): string {
  const safe = Number.isFinite(usd) && usd > 0 ? usd : 0;
  return "$" + safe.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/** KasGate Pay reconciliation statuses that count as confirmed, settled, or reconciled sales. */
export const CONFIRMED_PAY_ORDER_STATUSES = ["kas_confirmed", "stablecoin_settled", "reconciled"] as const;

/**
 * True when a Pay order reached a confirmed state (kas_confirmed, stablecoin_settled, or reconciled).
 * Pending, unpaid, expired, and failed orders return false.
 */
export function isConfirmedPayOrder(order: Pick<PayOrder, "reconciliation_status"> | null | undefined): boolean {
  if (!order) return false;
  const status = typeof order.reconciliation_status === "string" ? order.reconciliation_status.trim().toLowerCase() : "";
  return (CONFIRMED_PAY_ORDER_STATUSES as readonly string[]).includes(status);
}

/** All-time KasGate Pay totals computed only from confirmed orders. */
export interface ConfirmedPayOrdersTotals {
  confirmedOrders: number;
  grossUsd: number;
  netKas: number;
  /** Exact net KAS in integer sompi, kept for precise display. */
  netSompi?: string;
}

/**
 * Sums gross USD and net KAS strictly from confirmed KasGate Pay orders (the same confirmed predicate used by
 * "Confirmed payments"). The gateway list summary sums every order, including pending ones, so it is not used here.
 */
export function sumConfirmedPayOrders(orders: readonly PayOrder[] | null | undefined): ConfirmedPayOrdersTotals {
  const totals: ConfirmedPayOrdersTotals = { confirmedOrders: 0, grossUsd: 0, netKas: 0, netSompi: "0" };
  if (!Array.isArray(orders)) return totals;
  let netSompi = 0n;
  for (const order of orders) {
    if (!isConfirmedPayOrder(order)) continue;
    totals.confirmedOrders += 1;
    totals.grossUsd += parseFiniteNonNeg(order.amount_usd);
    totals.netKas += parseFiniteNonNeg(order.net_settlement_kas);
    netSompi += parseSompi(order.net_settlement_sompi) ?? summarySompi(order.net_settlement_kas);
  }
  totals.netSompi = netSompi.toString();
  return totals;
}

/**
 * Computes store USD/KAS sales summary strictly from real fetched dashboard responses.
 * Pay order totals come from confirmed orders only (all time); API analytics cover the selected analytics range
 * (last 30 days by default). Returns zeroed values honestly when no sales exist yet.
 */
export function computeSalesSummary(input: {
  confirmedPayOrders?: ConfirmedPayOrdersTotals | null;
  analytics?: MerchantAnalytics | null;
}): SalesSummary {
  const pay = input.confirmedPayOrders ?? null;
  const confirmedPay = pay ? parseFiniteNonNeg(pay.confirmedOrders) : 0;
  const confirmedApi = parseFiniteNonNeg(input.analytics?.total_calls);
  const confirmedPayments = confirmedPay + confirmedApi;

  const payUsd = pay ? parseFiniteNonNeg(pay.grossUsd) : 0;
  const apiUsd = parseFiniteNonNeg(input.analytics?.usd_value);
  const totalUsd = payUsd + apiUsd;

  const payKas = pay ? parseFiniteNonNeg(pay.netKas) : 0;
  const apiKas = sompiStringToKas(input.analytics?.merchant_sompi);
  const totalKas = payKas + apiKas;
  const paySompi = pay ? (parseSompi(pay.netSompi) ?? summarySompi(payKas)) : 0n;
  const apiSompi = parseSompi(input.analytics?.merchant_sompi) ?? 0n;

  return {
    confirmedPayments,
    totalUsd,
    totalKas,
    totalUsdFormatted: formatUsdSummary(totalUsd),
    totalKasFormatted: formatExactKas(paySompi + apiSompi) + " KAS",
  };
}

/**
 * Strictly gated signed receipt path for a PayOrder row.
 * GET /v1/pay/orders (and the order detail) return the signed receipt as receipt_proof, so the link is gated on
 * receipt_proof only. itemized_receipt (the display breakdown) and any receipt field never unlock the link.
 * Returns null when the order has no signed receipt proof or no valid 64-hex KAS txid.
 */
export function payOrderSignedReceiptHref(order: PayOrder | null | undefined): string | null {
  if (!order) return null;
  const proof = (order as { receipt_proof?: unknown }).receipt_proof;
  const receiptCandidate =
    proof !== null && typeof proof === "object" && !Array.isArray(proof)
      ? (proof as Record<string, unknown>)
      : typeof proof === "string"
        ? proof
        : null;
  return sessionSignedReceiptHref({
    receipt: receiptCandidate,
    txid: null,
    kas_tx_id: order.kas_tx_id ?? null,
  });
}
