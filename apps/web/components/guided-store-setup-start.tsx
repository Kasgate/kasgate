"use client";

import { ArrowRight, Loader2, ShieldCheck, Store } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  normalizeOnboardingConfig,
  type GuidedOnboardingPlatform,
  type GuidedOnboardingSession,
  type GuidedOnboardingShopifyMode,
} from "@/lib/guided-onboarding";
import { ErrorBanner } from "./ui";

export function GuidedStoreSetupStart({
  initialPlatform = "woocommerce",
}: {
  initialPlatform?: GuidedOnboardingPlatform;
}) {
  const router = useRouter();
  const [loadingConfig, setLoadingConfig] = useState(true);
  const [enabled, setEnabled] = useState(false);
  const [platform, setPlatform] = useState<GuidedOnboardingPlatform>(initialPlatform);
  const [storeUrl, setStoreUrl] = useState("");
  const [shopifyMode, setShopifyMode] = useState<GuidedOnboardingShopifyMode>("pay_link");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    fetch("/api/onboarding/config", { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : { enabled: false }))
      .then((raw) => {
        if (!cancelled) setEnabled(normalizeOnboardingConfig(raw).enabled);
      })
      .catch(() => {
        if (!cancelled) setEnabled(false);
      })
      .finally(() => {
        if (!cancelled) setLoadingConfig(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleStart(event: React.FormEvent) {
    event.preventDefault();
    const trimmedUrl = storeUrl.trim();
    if (!trimmedUrl) {
      setError("Enter your storefront URL to start Guided Store Setup.");
      return;
    }

    setStarting(true);
    setError(null);
    try {
      const payload =
        platform === "shopify"
          ? { platform, store_url: trimmedUrl, shopify_mode: shopifyMode }
          : { platform, store_url: trimmedUrl };
      const session = await apiFetch<GuidedOnboardingSession>("/api/onboarding/sessions", {
        method: "POST",
        body: payload,
      });
      router.push(`/onboarding/assistant/${encodeURIComponent(session.id)}`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.push(`/onboarding?path=store&next=guided&platform=${encodeURIComponent(platform)}`);
        return;
      }
      setError(errorMessage(err));
      setStarting(false);
    }
  }

  if (loadingConfig) {
    return (
      <div className="mx-auto max-w-2xl px-4 py-12">
        <div className="card flex items-center gap-3 p-6 text-sm text-zinc-400">
          <Loader2 className="h-4 w-4 animate-spin text-kas-400" aria-hidden />
          Checking Guided Store Setup availability
        </div>
      </div>
    );
  }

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

  return (
    <div className="mx-auto max-w-2xl px-4 py-12">
      <form onSubmit={handleStart} className="card space-y-6 p-6" data-testid="guided-store-setup-start-form">
        <div>
          <span className="badge border-kas-700/60 bg-kas-900/50 text-xs text-kas-300">Optional helper</span>
          <h1 className="mt-3 text-2xl font-semibold text-zinc-50">Start Guided Store Setup</h1>
          <p className="mt-2 text-sm text-zinc-400">
            Stage KasGate Pay on Testnet first, approve every configuration change before it runs, and verify a live Testnet checkout before promoting to Mainnet.
          </p>
        </div>

        <div className="rounded-lg border border-kas-800/60 bg-kas-950/30 p-3 text-xs text-zinc-300">
          <div className="flex items-start gap-2">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-kas-400" aria-hidden />
            <span>
              Non custodial setup: KasGate uses scoped store credentials and never asks for wallet seeds or private keys.
            </span>
          </div>
        </div>

        <div className="space-y-2">
          <p className="text-xs font-medium text-zinc-300">Choose your storefront platform</p>
          <div className="grid gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Storefront platform">
            {[
              { id: "woocommerce", label: "WooCommerce", desc: "WordPress plugin pairing" },
              { id: "shopify", label: "Shopify", desc: "Pay Link or Partner Bridge" },
            ].map((option) => (
              <button
                key={option.id}
                type="button"
                role="radio"
                aria-checked={platform === option.id}
                onClick={() => setPlatform(option.id as GuidedOnboardingPlatform)}
                className={`rounded-lg border p-3 text-left transition ${
                  platform === option.id
                    ? "border-kas-500 bg-kas-500/10 text-zinc-100"
                    : "border-zinc-800 bg-zinc-950/60 text-zinc-300 hover:border-zinc-700"
                }`}
              >
                <p className="text-sm font-medium">{option.label}</p>
                <p className="mt-0.5 text-xs text-zinc-400">{option.desc}</p>
              </button>
            ))}
          </div>
        </div>

        <div>
          <label htmlFor="start-store-url" className="label">
            Store URL
          </label>
          <input
            id="start-store-url"
            type="url"
            required
            placeholder="https://yourstore.com"
            value={storeUrl}
            onChange={(e) => setStoreUrl(e.target.value)}
            disabled={starting}
            className="input w-full"
          />
          <p className="mt-1.5 text-xs text-zinc-500">
            Enter your public storefront URL, including https://.
          </p>
        </div>

        {platform === "shopify" ? (
          <div className="space-y-2">
            <p className="text-xs font-medium text-zinc-300">Shopify connection mode</p>
            <div className="grid gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Shopify connection mode">
              <button
                type="button"
                role="radio"
                aria-checked={shopifyMode === "pay_link"}
                onClick={() => setShopifyMode("pay_link")}
                className={`rounded-lg border p-3 text-left text-xs transition ${
                  shopifyMode === "pay_link"
                    ? "border-kas-500 bg-kas-500/10 text-zinc-100"
                    : "border-zinc-800 bg-zinc-950/60 text-zinc-300 hover:border-zinc-700"
                }`}
              >
                <p className="font-medium">Pay Link (Default)</p>
                <p className="mt-1 text-zinc-400">
                  Embeddable Pay buttons and hosted Checkout Links with no Partner approval required.
                </p>
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={shopifyMode === "partner_bridge"}
                onClick={() => setShopifyMode("partner_bridge")}
                className={`rounded-lg border p-3 text-left text-xs transition ${
                  shopifyMode === "partner_bridge"
                    ? "border-kas-500 bg-kas-500/10 text-zinc-100"
                    : "border-zinc-800 bg-zinc-950/60 text-zinc-300 hover:border-zinc-700"
                }`}
              >
                <p className="font-medium">Partner Dev Bridge (Opt in)</p>
                <p className="mt-1 text-zinc-400">
                  Connect a custom Shopify Payments Partner bridge via OAuth.
                </p>
              </button>
            </div>
          </div>
        ) : null}

        <ErrorBanner message={error} />

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="submit"
            disabled={starting || !storeUrl.trim()}
            className="btn-primary min-h-[44px] px-5 text-sm"
          >
            {starting ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                Creating session
              </>
            ) : (
              <>
                Start Guided Store Setup
                <ArrowRight className="h-4 w-4" aria-hidden />
              </>
            )}
          </button>
          <Link href="/onboarding?path=store" className="btn-secondary min-h-[44px] px-4 text-sm">
            Standard store onboarding
          </Link>
        </div>
      </form>
    </div>
  );
}
