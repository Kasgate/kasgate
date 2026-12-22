"use client";

import { KeyRound, LogOut, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { defaultRange, type DateRange } from "@/lib/range";
import { shortAddress } from "@/lib/format";
import type { EndpointRead, MerchantKeyIssued, MerchantRead } from "@/lib/types";
import { AnalyticsPanel } from "./analytics-panel";
import { ApiKeyReveal } from "./api-key-reveal";
import { EndpointsPanel } from "./endpoints-panel";
import { AutoCreditPanel } from "./auto-credit-panel";
import { PrepaidPanel } from "./prepaid-panel";
import { RefundsPanel } from "./refunds-panel";
import { TrialsPanel } from "./trials-panel";
import { WebhooksPanel } from "./webhooks-panel";
import { SettlementsPanel } from "./settlements-panel";
import { ChannelsPanel } from "./channels-panel";
import { KasGateMark } from "./kasgate-mark";
import { OfframpHooksPanel } from "./offramp-hooks-panel";
import { PayOpsPanel } from "./pay-ops-panel";
import { PaymentLinksPanel } from "./payment-links-panel";
import { PosPinsPanel } from "./pos-pins-panel";
import { StablecoinSettlementPanel } from "./stablecoin-settlement-panel";
import { TaxExport } from "./tax-export";
import { ErrorBanner, Spinner } from "./ui";

const DASHBOARD_SECTIONS: readonly (readonly [string, string])[] = [
  ["overview", "Overview"],
  ["endpoints", "Endpoints"],
  ["settlements", "Settlements"],
  ["pay", "KasGate Pay"],
  ["channels", "Channels & prepaid"],
  ["refunds", "Refunds & credit"],
  ["integrations", "Trials & webhooks"],
];

/**
 * Dashboard section switcher: a sticky, horizontally scrollable tab bar on small screens (375px) and a sticky
 * sidebar on large screens. Each tab jumps to its section; every section stays on the page.
 */
function DashboardSectionNav() {
  return (
    <nav
      aria-label="Dashboard sections"
      data-dashboard-nav=""
      className="sticky top-16 z-20 -mx-4 mb-6 border-b border-zinc-800/80 bg-zinc-950/95 px-4 py-2 backdrop-blur lg:top-20 lg:mx-0 lg:mb-0 lg:self-start lg:border-b-0 lg:bg-transparent lg:px-0 lg:py-0"
    >
      <ul className="flex flex-wrap gap-1.5 pb-1 lg:flex-col lg:overflow-visible lg:rounded-xl lg:border lg:border-zinc-800 lg:bg-zinc-950/60 lg:p-2">
        {DASHBOARD_SECTIONS.map(([id, label]) => (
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
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [range, setRange] = useState<DateRange>(() => defaultRange(30));
  const [reloadKey, setReloadKey] = useState(0);
  const [rotating, setRotating] = useState(false);
  const [newKey, setNewKey] = useState<string | null>(null);

  const toLogin = useCallback(() => {
    window.location.assign("/login");
  }, []);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [me, list] = await Promise.all([apiFetch<MerchantRead>("/api/merchant"), apiFetch<EndpointRead[]>("/api/endpoints")]);
      setMerchant(me);
      setEndpoints(list);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        toLogin();
        return;
      }
      setError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [toLogin]);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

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

  return (
    <div className="mx-auto max-w-7xl space-y-8 px-4 py-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3" data-product-brand="">
          <KasGateMark className="h-9 w-auto flex-none" />
          <div className="min-w-0">
          <h1 className="text-2xl font-semibold text-zinc-100">{merchant ? merchant.display_name : "Dashboard"}</h1>
          {merchant ? <p className="font-mono text-xs text-zinc-500">payouts → {shortAddress(merchant.kaspa_address)}</p> : null}
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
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
        <div className="lg:grid lg:grid-cols-[13rem_minmax(0,1fr)] lg:gap-8" data-dashboard-layout="">
          <DashboardSectionNav />
          <div className="min-w-0 space-y-10">
            <div id="dash-overview" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="overview">
              <TaxExport range={range} onRangeChange={setRange} endpoints={endpoints} />
              <AnalyticsPanel range={range} reloadKey={reloadKey} />
            </div>
            <div id="dash-endpoints" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="endpoints">
              <EndpointsPanel endpoints={endpoints} onChanged={() => setReloadKey((k) => k + 1)} onUnauthorized={toLogin} />
            </div>
            <div id="dash-settlements" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="settlements">
              <SettlementsPanel endpoints={endpoints} reloadKey={reloadKey} />
            </div>
            <div id="dash-pay" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="pay">
              <PaymentLinksPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
              <PosPinsPanel merchantId={merchant.id} reloadKey={reloadKey} onUnauthorized={toLogin} />
              <OfframpHooksPanel reloadKey={reloadKey} onUnauthorized={toLogin} sellKasEnabled={sellKasEnabled} />
              <PayOpsPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
              <StablecoinSettlementPanel onUnauthorized={toLogin} />
            </div>
            <div id="dash-channels" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="channels">
              <ChannelsPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
              <PrepaidPanel endpoints={endpoints} reloadKey={reloadKey} />
            </div>
            <div id="dash-refunds" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="refunds">
              <RefundsPanel merchant={merchant} reloadKey={reloadKey} onMerchantChange={setMerchant} onUnauthorized={toLogin} />
              <AutoCreditPanel reloadKey={reloadKey} onUnauthorized={toLogin} />
            </div>
            <div id="dash-integrations" className="min-w-0 scroll-mt-32 space-y-8 lg:scroll-mt-24" data-dashboard-section="integrations">
              <TrialsPanel endpoints={endpoints} reloadKey={reloadKey} />
              <WebhooksPanel reloadKey={reloadKey} />
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
