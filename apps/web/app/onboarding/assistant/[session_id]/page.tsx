import type { Metadata } from "next";
import { ArrowRight, Store } from "lucide-react";
import Link from "next/link";
import { GuidedStoreSetupWizard } from "@/components/guided-store-setup-wizard";
import { isGuidedOnboardingEnabled } from "@/lib/server/guided-onboarding-proxy";

export const metadata: Metadata = {
  title: "Guided Store Setup",
  description: "Interactive 5 step Guided Store Setup with live Action Log and one tap rollback.",
};

export const dynamic = "force-dynamic";

function firstParam(value: string | string[] | undefined): string {
  return typeof value === "string" ? value : "";
}

export default async function GuidedStoreSetupSessionPage({
  params,
  searchParams,
}: {
  params: Promise<{ session_id: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const enabled = await isGuidedOnboardingEnabled();
  if (!enabled) {
    return (
      <div className="mx-auto max-w-2xl px-4 py-12">
        <div className="card space-y-4 p-6" data-testid="guided-store-setup-disabled">
          <div className="flex items-center gap-2 text-kas-400">
            <Store className="h-5 w-5" aria-hidden />
            <span className="text-xs font-medium uppercase tracking-wider">Guided Store Setup</span>
          </div>
          <h1 className="text-2xl font-semibold text-zinc-50">Guided Store Setup is not enabled on this network yet</h1>
          <p className="text-sm text-zinc-400">
            You can still connect WooCommerce or Shopify today using our standard self serve store onboarding flow and merchant guides.
          </p>
          <div className="flex flex-wrap gap-3 pt-2">
            <Link href="/onboarding?path=store" className="btn-primary min-h-[44px] px-4 text-sm">
              Open store onboarding
              <ArrowRight className="h-4 w-4" aria-hidden />
            </Link>
            <Link href="/docs/woocommerce" className="btn-secondary min-h-[44px] px-4 text-sm">
              WooCommerce guide
            </Link>
            <Link href="/docs/shopify" className="btn-secondary min-h-[44px] px-4 text-sm">
              Shopify guide
            </Link>
          </div>
        </div>
      </div>
    );
  }

  const [{ session_id }, resolvedSearch] = await Promise.all([params, searchParams]);
  const initialOAuthParams = {
    code: firstParam(resolvedSearch.code) || firstParam(resolvedSearch.oauth_code),
    state: firstParam(resolvedSearch.state),
    shop: firstParam(resolvedSearch.shop),
    hmac: firstParam(resolvedSearch.hmac),
    timestamp: firstParam(resolvedSearch.timestamp),
    host: firstParam(resolvedSearch.host),
  };

  return (
    <GuidedStoreSetupWizard
      sessionId={session_id}
      initialOAuthParams={initialOAuthParams}
    />
  );
}
