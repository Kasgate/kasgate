"use client";

import {
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Circle,
  Code2,
  ExternalLink,
  KeyRound,
  LogOut,
  Plus,
  RefreshCw,
  Store,
  X,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import {
  CONFIRMED_PAY_ORDER_STATUSES,
  computeSalesSummary,
  deriveOnboardingChecklist,
  sumConfirmedPayOrders,
  type ConfirmedPayOrdersTotals,
  resolveDashboardTabForHash,
  type DashboardTab,
} from "@/lib/dashboard-ux";
import {
  consumeOneTimeApiKey,
  formatPayoutHeaderSummary,
  isMerchantPayoutConfigured,
} from "@/lib/walletless";
import type { MerchantPaymentLink } from "@/lib/pay-links";
import { ORDERS_MAX_LIMIT, type PayOrder, type PayOrdersPage } from "@/lib/pay-ops";
import { defaultRange, type DateRange } from "@/lib/range";
import type { EndpointRead, MerchantAnalytics, MerchantKeyIssued, MerchantRead } from "@/lib/types";
import { AgentBudgetsPanel } from "./agent-budgets-panel";
import { AnalyticsPanel } from "./analytics-panel";
import { ApiKeyReveal } from "./api-key-reveal";
import { AutoCreditPanel } from "./auto-credit-panel";
import { ChannelsPanel } from "./channels-panel";
import { CopyButton } from "./copy-button";
import { EndpointsPanel } from "./endpoints-panel";
import { KasGateMark } from "./kasgate-mark";
import { OfframpHooksPanel } from "./offramp-hooks-panel";
import { PasskeysPanel } from "./passkeys-panel";
import { MerchantShowcasePanel } from "./merchant-showcase-panel";
import { PayOpsPanel } from "./pay-ops-panel";
import { PayoutSetupPanel } from "./payout-setup-panel";
import { ShopifyLogo, WooCommerceLogo } from "./pay-surfaces";
import { PaymentLinksPanel } from "./payment-links-panel";
import { PosPinsPanel } from "./pos-pins-panel";
import { PrepaidPanel } from "./prepaid-panel";
import { RefundsPanel } from "./refunds-panel";
import { SettlementsPanel } from "./settlements-panel";
import { StablecoinSettlementPanel } from "./stablecoin-settlement-panel";
import { TaxExport } from "./tax-export";
import { TrialsPanel } from "./trials-panel";
import { ErrorBanner, Spinner } from "./ui";
import { L1WebhooksPanel } from "./l1-webhooks-panel";
import { WebhooksPanel } from "./webhooks-panel";

const ONBOARDING_DISMISS_KEY = "kasgate_dashboard_onboarding_dismissed_v1";

const STORE_SECTIONS: readonly (readonly [string, string])[] = [
  ["pay", "Pay Links & POS"],
  ["store-plugins", "WooCommerce & Shopify"],
  ["showcase", "Merchants showcase"],
  ["pay-ops", "Orders & Receipts"],
  ["payout", "Payout settings"],
  ["security", "Security & Passkeys"],
  ["overview", "Analytics & tax"],
  ["refunds", "Refunds & credit"],
];

const DEV_SECTIONS: readonly (readonly [string, string])[] = [
  ["api-keys", "API keys"],
  ["endpoints", "402 Endpoints"],
  ["settlements", "Settlements"],
  ["channels", "Channels & prepaid"],
  ["l1-webhooks", "Kaspa L1 webhooks"],
  ["agent-budgets", "Agent Budgets"],
  ["integrations", "Webhooks & trials"],
];

/** Safety cap on pages fetched per confirmed status when totalling store sales. */
const SALES_MAX_PAGES_PER_STATUS = 25;

/**
 * Loads every KasGate Pay order in the confirmed reconciliation states (kas_confirmed, stablecoin_settled,
 * reconciled) and totals only those orders. Pending, unpaid, expired, and failed orders are never requested or summed.
 */
async function fetchConfirmedPayOrdersTotals(): Promise<ConfirmedPayOrdersTotals> {
  const totals: ConfirmedPayOrdersTotals = { confirmedOrders: 0, grossUsd: 0, netKas: 0 };
  for (const status of CONFIRMED_PAY_ORDER_STATUSES) {
    const orders: PayOrder[] = [];
    let offset = 0;
    for (let page = 0; page < SALES_MAX_PAGES_PER_STATUS; page += 1) {
      const res = await apiFetch<PayOrdersPage>(
        "/api/pay/orders?status=" + status + "&limit=" + ORDERS_MAX_LIMIT + "&offset=" + offset,
      );
      const batch = Array.isArray(res?.orders) ? res.orders : [];
      orders.push(...batch);
      offset += batch.length;
      const total = typeof res?.total === "number" ? res.total : offset;
      if (batch.length === 0 || offset >= total) break;
    }
    const part = sumConfirmedPayOrders(orders);
    totals.confirmedOrders += part.confirmedOrders;
    totals.grossUsd += part.grossUsd;
    totals.netKas += part.netKas;
  }
  return totals;
}

interface PosPinSummary {
  id?: string;
  is_active?: boolean;
  revoked_at?: string | null;
}

function normalizeLinksList(payload: unknown): MerchantPaymentLink[] {
  if (Array.isArray(payload)) return payload as MerchantPaymentLink[];
  if (payload && typeof payload === "object" && Array.isArray((payload as { links?: unknown }).links)) {
    return (payload as { links: MerchantPaymentLink[] }).links;
  }
  return [];
}

function normalizePinsList(payload: unknown): PosPinSummary[] {
  if (Array.isArray(payload)) return payload as PosPinSummary[];
  if (payload && typeof payload === "object" && Array.isArray((payload as { pins?: unknown }).pins)) {
    return (payload as { pins: PosPinSummary[] }).pins;
  }
  return [];
}

/**
 * Dashboard section switcher: a sticky bar on small screens (375px) and a sticky sidebar on large screens.
 */
function DashboardSectionNav({ tab }: { tab: DashboardTab }) {
  const sections = tab === "store" ? STORE_SECTIONS : DEV_SECTIONS;
  return (
    <nav
      aria-label="Dashboard sections"
      data-dashboard-nav=""
      className="sticky top-16 z-20 -mx-4 mb-6 border-b border-zinc-800/80 bg-zinc-950/95 px-4 py-2 backdrop-blur lg:top-20 lg:mx-0 lg:mb-0 lg:self-start lg:border-b-0 lg:bg-transparent lg:px-0 lg:py-0"
    >
      <ul className="flex flex-wrap gap-1.5 pb-1 lg:flex-col lg:overflow-visible lg:rounded-xl lg:border lg:border-zinc-800 lg:bg-zinc-950/60 lg:p-2">
        {sections.map(([id, label]) => (
          <li key={id} className="flex-none">
            <a
              href={"#dash-" + id}
              data-dashboard-nav-item={id}
              className="inline-flex min-h-[44px] items-center whitespace-nowrap rounded-lg border border-zinc-800 px-3 text-sm text-zinc-300 hover:border-zinc-600 hover:text-zinc-100 lg:flex lg:w-full lg:border-transparent"
            >
              {label}
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}

export function DashboardClient({ sellKasEnabled = false }: { sellKasEnabled?: boolean }) {
  const [merchant, setMerchant] = useState<MerchantRead | null>(null);
  const [endpoints, setEndpoints] = useState<EndpointRead[]>([]);
  const [payLinks, setPayLinks] = useState<MerchantPaymentLink[]>([]);
  const [posPins, setPosPins] = useState<PosPinSummary[]>([]);
  const [confirmedPayTotals, setConfirmedPayTotals] = useState<ConfirmedPayOrdersTotals | null>(null);
  const [analyticsSummary, setAnalyticsSummary] = useState<MerchantAnalytics | null>(null);

  const [activeTab, setActiveTab] = useState<DashboardTab>("store");
  const [checklistOpen, setChecklistOpen] = useState(true);
  const [checklistDismissed, setChecklistDismissed] = useState(false);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [range, setRange] = useState<DateRange>(() => defaultRange(30));
  const [reloadKey, setReloadKey] = useState(0);
  const [rotating, setRotating] = useState(false);
  const [newKey, setNewKey] = useState<string | null>(null);

  const toLogin = useCallback(() => {
    window.location.assign("/login");
  }, []);

  // Restore onboarding dismissal preference from localStorage
  useEffect(() => {
    try {
      if (window.localStorage.getItem(ONBOARDING_DISMISS_KEY) === "1") {
        setChecklistDismissed(true);
      }
    } catch {
      /* ignore storage errors */
    }
  }, []);

  // Deep link ?tab=showcase, ?tab=l1-webhooks, or ?tab=agent-budgets opens the matching dashboard tab and section.
  useEffect(() => {
    if (typeof window === "undefined") return;
    const tabParam = new URLSearchParams(window.location.search).get("tab");
    if (tabParam === "showcase") {
      setActiveTab("store");
      if (loading || !merchant) return;
      const timer = window.setTimeout(() => {
        const el = document.getElementById("dash-showcase");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }, 50);
      return () => window.clearTimeout(timer);
    }
    if (tabParam === "agent-budgets") {
      setActiveTab("developers");
      if (loading || !merchant) return;
      const timer = window.setTimeout(() => {
        const el = document.getElementById("dash-agent-budgets");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }, 50);
      return () => window.clearTimeout(timer);
    }
    if (tabParam === "l1-webhooks") {
      setActiveTab("developers");
      if (loading || !merchant) return;
      const timer = window.setTimeout(() => {
        const el = document.getElementById("dash-l1-webhooks");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }, 50);
      return () => window.clearTimeout(timer);
    }
  }, [loading, merchant]);

  // Sync tab + scroll position from URL hash (#dash-pay activates Store / Payments)
  const syncHash = useCallback((hash: string) => {
    if (!hash) return;
    const nextTab = resolveDashboardTabForHash(hash);
    setActiveTab(nextTab);
    const id = hash.replace(/^#/, "");
    if (!id) return;
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => {
        const el = document.getElementById(id);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    });
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    if (window.location.hash) {
      syncHash(window.location.hash);
    }
    const onHashChange = () => syncHash(window.location.hash);
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, [syncHash]);

  // Re-scroll to hash target once initial dashboard data finishes loading
  useEffect(() => {
    if (!loading && merchant && typeof window !== "undefined" && window.location.hash) {
      syncHash(window.location.hash);
    }
  }, [loading, merchant, syncHash]);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [me, list] = await Promise.all([
        apiFetch<MerchantRead>("/api/merchant"),
        apiFetch<EndpointRead[]>("/api/endpoints"),
      ]);
      setMerchant(me);
      setEndpoints(list);

      // Load real store onboarding & sales summary data in parallel without blocking primary render
      const [linksRes, pinsRes, ordersRes, analyticsRes] = await Promise.allSettled([
        apiFetch<unknown>("/api/pay/links"),
        apiFetch<unknown>("/api/pos/pins"),
        fetchConfirmedPayOrdersTotals(),
        apiFetch<MerchantAnalytics>(`/api/analytics?from=${encodeURIComponent(range.from)}&to=${encodeURIComponent(range.to)}`),
      ]);
      if (linksRes.status === "fulfilled") setPayLinks(normalizeLinksList(linksRes.value));
      if (pinsRes.status === "fulfilled") setPosPins(normalizePinsList(pinsRes.value));
      if (ordersRes.status === "fulfilled") setConfirmedPayTotals(ordersRes.value);
      if (analyticsRes.status === "fulfilled") setAnalyticsSummary(analyticsRes.value ?? null);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        toLogin();
        return;
      }
      setError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [toLogin, range.from, range.to]);

  useEffect(() => {
    const stashed = consumeOneTimeApiKey();
    if (stashed) setNewKey(stashed);
  }, []);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  const salesSummary = useMemo(
    () => computeSalesSummary({ confirmedPayOrders: confirmedPayTotals, analytics: analyticsSummary }),
    [confirmedPayTotals, analyticsSummary],
  );

  const onboarding = useMemo(
    () =>
      deriveOnboardingChecklist({
        kaspaAddress: merchant?.kaspa_address,
        payoutConfigured: isMerchantPayoutConfigured(merchant),
        payLinks,
        posPins,
        confirmedPaymentCount: (confirmedPayTotals?.confirmedOrders ?? 0) + (analyticsSummary?.total_calls ?? 0),
        isTestnet: IS_TESTNET,
      }),
    [merchant, payLinks, posPins, confirmedPayTotals, analyticsSummary?.total_calls],
  );

  function jumpToSection(hash: string) {
    if (typeof window !== "undefined") {
      window.history.replaceState(null, "", hash);
    }
    syncHash(hash);
  }

  function dismissChecklist() {
    setChecklistDismissed(true);
    try {
      window.localStorage.setItem(ONBOARDING_DISMISS_KEY, "1");
    } catch {
      /* ignore */
    }
  }

  async function rotateKey() {
    const confirmed = window.confirm(
      "Rotate your API key?\n\nThe current API key stops working immediately; update any scripts or services that use it. The new key is shown once. This browser gets a fresh wallet session automatically.",
    );
    if (!confirmed) return;
    setRotating(true);
    setError(null);
    try {
      const result = await apiFetch<MerchantKeyIssued>("/api/merchant/rotate-key", { method: "POST" });
      setMerchant(result.merchant);
      setNewKey(result.api_key);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        toLogin();
        return;
      }
      setError(errorMessage(e));
    } finally {
      setRotating(false);
    }
  }

  async function signOut() {
    try {
      await apiFetch<undefined>("/api/session", { method: "DELETE" });
    } finally {
      window.location.assign("/");
    }
  }

  const showOnboarding = !checklistDismissed || !onboarding.allDone;

  return (
    <div className="mx-auto max-w-7xl space-y-6 px-4 py-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3" data-product-brand="">
          <KasGateMark className="h-9 w-auto flex-none" />
          <div className="min-w-0">
            <h1 className="text-2xl font-semibold text-zinc-100">{merchant ? merchant.display_name : "Dashboard"}</h1>
            {merchant ? (
              formatPayoutHeaderSummary(merchant) ? (
                <p className="font-mono text-xs text-zinc-500">{formatPayoutHeaderSummary(merchant)}</p>
              ) : (
                <button
                  type="button"
                  onClick={() => jumpToSection("#dash-payout")}
                  className="text-left font-mono text-xs text-amber-300 hover:underline"
                >
                  Payout not set (configure now)
                </button>
              )
            ) : null}
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <Link href="/sell" className="btn-primary whitespace-nowrap" data-dashboard-list-api="">
            <Plus className="h-4 w-4" aria-hidden />
            List your API
          </Link>
          <button type="button" className="btn-secondary whitespace-nowrap" onClick={() => setReloadKey((k) => k + 1)}>
            <RefreshCw className="h-4 w-4" aria-hidden />
            Refresh
          </button>
          <button type="button" className="btn-secondary whitespace-nowrap" onClick={() => void rotateKey()} disabled={rotating || !merchant}>
            <KeyRound className="h-4 w-4" aria-hidden />
            {rotating ? "Rotating…" : "Rotate key"}
          </button>
          <button type="button" className="btn-ghost whitespace-nowrap" onClick={() => void signOut()}>
            <LogOut className="h-4 w-4" aria-hidden />
            Sign out
          </button>
        </div>
      </div>

      <ErrorBanner message={error} />
      {newKey ? <ApiKeyReveal apiKey={newKey} title="New API key (shown once)" doneLabel="Done" onDone={() => setNewKey(null)} /> : null}
      {loading ? <Spinner label="Loading your dashboard…" /> : null}

      {!loading && merchant ? (
        <div className="space-y-6">
          {showOnboarding ? (
            <section
              aria-labelledby="onboarding-checklist-heading"
              data-testid="dashboard-onboarding-checklist"
              className="card border-[#72b9a8]/35 bg-[linear-gradient(135deg,rgba(114,185,168,0.07),transparent_55%)] p-4 sm:p-5"
            >
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 id="onboarding-checklist-heading" className="text-base font-semibold text-zinc-100">
                      Get started with KasGate
                    </h2>
                    <span className="badge border-kas-800 bg-kas-900/30 font-mono text-xs text-kas-300">
                      {onboarding.completedCount}/{onboarding.totalCount} complete
                    </span>
                  </div>
                  <p className="mt-0.5 text-xs text-zinc-400">
                    {onboarding.allDone
                      ? "Your store is ready for live KAS, USDC, and USDT payments."
                      : "Complete these three steps to start accepting payments."}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    className="btn-ghost px-2.5 py-1.5 text-xs"
                    aria-expanded={checklistOpen}
                    onClick={() => setChecklistOpen((v) => !v)}
                  >
                    {checklistOpen ? <ChevronUp className="h-4 w-4" aria-hidden /> : <ChevronDown className="h-4 w-4" aria-hidden />}
                    {checklistOpen ? "Hide" : "Show"}
                  </button>
                  {onboarding.allDone ? (
                    <button
                      type="button"
                      className="btn-ghost px-2.5 py-1.5 text-xs text-zinc-400 hover:text-zinc-200"
                      onClick={dismissChecklist}
                      aria-label="Dismiss checklist"
                    >
                      <X className="h-4 w-4" aria-hidden />
                      Dismiss
                    </button>
                  ) : null}
                </div>
              </div>

              {checklistOpen ? (
                <ol className="mt-4 grid gap-3 md:grid-cols-3">
                  {onboarding.steps.map((step) => (
                    <li
                      key={step.id}
                      data-onboarding-step={step.id}
                      data-onboarding-done={step.done ? "true" : "false"}
                      className="flex min-w-0 flex-col justify-between gap-3 rounded-lg border border-zinc-800 bg-zinc-950/75 p-3.5"
                    >
                      <div className="flex items-start gap-2.5">
                        {step.done ? (
                          <CheckCircle2 className="mt-0.5 h-4 w-4 flex-none text-kas-400" aria-hidden />
                        ) : (
                          <Circle className="mt-0.5 h-4 w-4 flex-none text-zinc-600" aria-hidden />
                        )}
                        <div className="min-w-0">
                          <p className="text-sm font-medium text-zinc-100">
                            {step.stepNumber}. {step.title}
                          </p>
                          <p className="mt-1 text-xs leading-relaxed text-zinc-400">{step.description}</p>
                        </div>
                      </div>
                      <div>
                        {step.targetHash ? (
                          <button
                            type="button"
                            className="btn-secondary min-h-[36px] w-full justify-center px-3 py-1.5 text-xs"
                            onClick={() => jumpToSection(step.targetHash!)}
                          >
                            {step.actionLabel}
                            <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                          </button>
                        ) : step.actionHref ? (
                          <Link
                            href={step.actionHref}
                            className="btn-secondary min-h-[36px] w-full justify-center px-3 py-1.5 text-xs"
                          >
                            {step.actionLabel}
                            <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                          </Link>
                        ) : null}
                      </div>
                    </li>
                  ))}
                </ol>
              ) : null}
            </section>
          ) : null}

          <div
            role="tablist"
            aria-label="Dashboard workspace"
            data-testid="dashboard-top-tabs"
            className="flex flex-wrap gap-2 border-b border-zinc-800 pb-3"
          >
            <button
              type="button"
              role="tab"
              id="dashboard-tab-store"
              aria-controls="dashboard-panel-store"
              aria-selected={activeTab === "store"}
              data-dashboard-tab="store"
              onClick={() => setActiveTab("store")}
              className={
                "inline-flex min-h-[44px] items-center gap-2 rounded-lg border px-4 py-2 text-sm font-medium transition " +
                (activeTab === "store"
                  ? "border-[#72b9a8]/60 bg-kas-950/60 text-kas-200"
                  : "border-zinc-800 bg-zinc-950/60 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200")
              }
            >
              <Store className="h-4 w-4" aria-hidden />
              Store / Payments
            </button>
            <button
              type="button"
              role="tab"
              id="dashboard-tab-developers"
              aria-controls="dashboard-panel-developers"
              aria-selected={activeTab === "developers"}
              data-dashboard-tab="developers"
              onClick={() => setActiveTab("developers")}
              className={
                "inline-flex min-h-[44px] items-center gap-2 rounded-lg border px-4 py-2 text-sm font-medium transition " +
                (activeTab === "developers"
                  ? "border-[#72b9a8]/60 bg-kas-950/60 text-kas-200"
                  : "border-zinc-800 bg-zinc-950/60 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200")
              }
            >
              <Code2 className="h-4 w-4" aria-hidden />
              Developers
            </button>
          </div>

          <div className="lg:grid lg:grid-cols-[13rem_minmax(0,1fr)] lg:gap-8" data-dashboard-layout="">
            <DashboardSectionNav tab={activeTab} />
            <div className="min-w-0">
              <div
                role="tabpanel"
                id="dashboard-panel-store"
                aria-labelledby="dashboard-tab-store"
                hidden={activeTab !== "store"}
                className={activeTab === "store" ? "min-w-0 space-y-10" : "hidden"}
                data-dashboard-panel="store"
              >
                  <section aria-label="Sales summary" data-testid="dashboard-sales-summary" className="grid gap-3 sm:grid-cols-3">
                    <div className="card min-w-0 p-4">
                      <p className="text-xs text-zinc-500">Confirmed payments</p>
                      <p className="mt-1 font-mono text-2xl font-semibold text-zinc-100" data-testid="summary-confirmed-count">
                        {salesSummary.confirmedPayments}
                      </p>
                      <p className="mt-1 text-[11px] text-zinc-500">All-time confirmed Pay orders plus API calls in the analytics date range</p>
                    </div>
                    <div className="card min-w-0 p-4">
                      <p className="text-xs text-zinc-500">Sales volume (USD)</p>
                      <p className="mt-1 font-mono text-2xl font-semibold text-zinc-100" data-testid="summary-usd-total">
                        {salesSummary.totalUsdFormatted}
                      </p>
                      <p className="mt-1 text-[11px] text-zinc-500">All-time confirmed Pay orders plus API revenue in the analytics date range</p>
                    </div>
                    <div className="card min-w-0 p-4">
                      <p className="text-xs text-zinc-500">Net received (KAS)</p>
                      <p className="mt-1 font-mono text-2xl font-semibold text-kas-300" data-testid="summary-kas-total">
                        {salesSummary.totalKasFormatted}
                      </p>
                      <p className="mt-1 text-[11px] text-zinc-500">All-time confirmed Pay orders plus API share in the analytics date range</p>
                    </div>
                  </section>

                  <div id="dash-pay" className="min-w-0 scroll-mt-64 space-y-8 sm:scroll-mt-40 lg:scroll-mt-24" data-dashboard-section="pay">
                    <PaymentLinksPanel reloadKey={reloadKey} onUnauthorized={toLogin} onJumpToPayout={() => jumpToSection("#dash-payout")} />
                    <PosPinsPanel merchantId={merchant.id} reloadKey={reloadKey} onUnauthorized={toLogin} />
                  </div>

                  <section id="dash-store-plugins" className="min-w-0 scroll-mt-32 space-y-3 lg:scroll-mt-24" data-dashboard-section="store-plugins">
                    <div>
                      <h2 className="text-lg font-medium text-zinc-100">Online store plugins</h2>
                      <p className="text-xs text-zinc-500">Connect WooCommerce or Shopify to accept KAS, USDC, and USDT at checkout.</p>
                    </div>
                    <div className="grid gap-4 sm:grid-cols-2">
                      <Link href="/docs/woocommerce" className="card flex items-start gap-3 p-4 transition hover:border-zinc-600">
                        <WooCommerceLogo className="mt-0.5 h-6 w-auto flex-none" />
                        <div className="min-w-0">
                          <p className="text-sm font-medium text-zinc-100">WooCommerce setup guide</p>
                          <p className="mt-1 text-xs text-zinc-400">Install the WordPress plugin, paste your API key, and test an order.</p>
                        </div>
                      </Link>
                      <Link href="/docs/shopify" className="card flex items-start gap-3 p-4 transition hover:border-zinc-600">
                        <ShopifyLogo className="mt-0.5 h-6 w-6 flex-none" />
                        <div className="min-w-0">
                          <p className="text-sm font-medium text-zinc-100">Shopify setup guide</p>
                          <p className="mt-1 text-xs text-zinc-400">Connect KasGate Pay as an offsite payment method with webhook confirmation.</p>
                        </div>
                      </Link>
                    </div>
                  </section>

                  <div id="dash-showcase-section" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="showcase">
                    <MerchantShowcasePanel onUnauthorized={toLogin} />
                  </div>

                  <div id="dash-pay-ops" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="pay-ops">
                    <PayOpsPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
                  </div>

                  <div id="dash-payout" className="min-w-0 scroll-mt-72 space-y-8 sm:scroll-mt-44 lg:scroll-mt-24" data-dashboard-section="payout">
                    <PayoutSetupPanel
                      merchant={merchant}
                      onUnauthorized={toLogin}
                      onUpdated={(summary) => {
                        setMerchant((prev) =>
                          prev
                            ? {
                                ...prev,
                                kaspa_address: summary.kaspa_address,
                                email: summary.email,
                                email_verified_at: summary.email_verified_at,
                                has_passkey: summary.has_passkey,
                                payout_configured: summary.payout_configured,
                                payout_profile: summary.payout_profile,
                              }
                            : prev,
                        );
                      }}
                    />
                    <StablecoinSettlementPanel onUnauthorized={toLogin} />
                    <OfframpHooksPanel reloadKey={reloadKey} onUnauthorized={toLogin} sellKasEnabled={sellKasEnabled} />
                  </div>

                  <div id="dash-security" className="min-w-0 scroll-mt-72 space-y-8 sm:scroll-mt-44 lg:scroll-mt-24" data-dashboard-section="security">
                    <PasskeysPanel reloadKey={reloadKey} onChanged={() => setReloadKey((k) => k + 1)} onUnauthorized={toLogin} />
                  </div>

                  <div id="dash-overview" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="overview">
                    <TaxExport range={range} onRangeChange={setRange} endpoints={endpoints} />
                    <AnalyticsPanel range={range} reloadKey={reloadKey} />
                  </div>

                  <div id="dash-refunds" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="refunds">
                    <RefundsPanel merchant={merchant} reloadKey={reloadKey} onMerchantChange={setMerchant} onUnauthorized={toLogin} />
                    <AutoCreditPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
                  </div>
              </div>

              <div
                role="tabpanel"
                id="dashboard-panel-developers"
                aria-labelledby="dashboard-tab-developers"
                hidden={activeTab !== "developers"}
                className={activeTab === "developers" ? "min-w-0 space-y-10" : "hidden"}
                data-dashboard-panel="developers"
              >
                  <section id="dash-api-keys" className="card min-w-0 scroll-mt-32 space-y-4 p-5 lg:scroll-mt-24" data-dashboard-section="api-keys">
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0">
                        <h2 className="text-lg font-medium text-zinc-100">API keys &amp; discovery</h2>
                        <p className="mt-0.5 text-xs text-zinc-500">
                          Use your Merchant ID and API key for WooCommerce, Shopify, webhooks, and GateKeeper 402 automation.
                        </p>
                      </div>
                      <button type="button" className="btn-secondary whitespace-nowrap text-xs" onClick={() => void rotateKey()} disabled={rotating}>
                        <KeyRound className="h-3.5 w-3.5" aria-hidden />
                        {rotating ? "Rotating…" : "Rotate API key"}
                      </button>
                    </div>
                    <div className="grid min-w-0 gap-3 sm:grid-cols-2">
                      <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/70 p-3">
                        <p className="text-xs text-zinc-500">Merchant ID</p>
                        <div className="mt-1 flex min-w-0 items-center justify-between gap-2">
                          <code className="min-w-0 flex-1 truncate font-mono text-xs text-zinc-200">{merchant.id}</code>
                          <CopyButton value={merchant.id} label="Copy" />
                        </div>
                      </div>
                      <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/70 p-3">
                        <p className="text-xs text-zinc-500">Gateway base URL</p>
                        <div className="mt-1 flex min-w-0 items-center justify-between gap-2">
                          <code className="min-w-0 flex-1 truncate font-mono text-xs text-kas-300">{GATEWAY_PUBLIC_URL}</code>
                          <CopyButton value={GATEWAY_PUBLIC_URL} label="Copy" />
                        </div>
                      </div>
                    </div>
                    <div className="flex flex-wrap gap-3 text-xs">
                      <Link href="/docs" className="text-kas-300 hover:underline">
                        Developer docs
                      </Link>
                      <a href="/openapi.json" target="_blank" rel="noopener noreferrer" className="text-kas-300 hover:underline">
                        OpenAPI 3.1 spec
                      </a>
                      <a href="/llms.txt" target="_blank" rel="noopener noreferrer" className="text-kas-300 hover:underline">
                        llms.txt
                      </a>
                    </div>
                  </section>

                  <div id="dash-endpoints" className="min-w-0 scroll-mt-52 space-y-8 sm:scroll-mt-40 lg:scroll-mt-24" data-dashboard-section="endpoints">
                    <EndpointsPanel endpoints={endpoints} onChanged={() => setReloadKey((k) => k + 1)} onUnauthorized={toLogin} onJumpToPayout={() => jumpToSection("#dash-payout")} />
                  </div>
                  <div id="dash-settlements" className="min-w-0 scroll-mt-52 space-y-8 sm:scroll-mt-40 lg:scroll-mt-24" data-dashboard-section="settlements">
                    <SettlementsPanel endpoints={endpoints} reloadKey={reloadKey} />
                  </div>
                  <div id="dash-channels" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="channels">
                    <ChannelsPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
                    <PrepaidPanel endpoints={endpoints} reloadKey={reloadKey} />
                  </div>
                  <div id="dash-l1-webhooks" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="l1-webhooks">
                    <L1WebhooksPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
                  </div>
                  <div id="dash-agent-budgets" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="agent-budgets">
                    <AgentBudgetsPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
                  </div>
                  <div id="dash-integrations" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="integrations">
                    <WebhooksPanel reloadKey={reloadKey} />
                    <TrialsPanel endpoints={endpoints} reloadKey={reloadKey} />
                  </div>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
