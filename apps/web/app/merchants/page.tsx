import type { Metadata } from "next";
import Link from "next/link";
import { BlockDagBackground } from "@/components/blockdag-background";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { MerchantsShowcaseExplorer } from "@/components/merchants-showcase-explorer";
import { gatewayRequest } from "@/lib/server/gateway";
import { readSessionToken } from "@/lib/server/session";
import { merchantCtaHref } from "@/lib/store-onboarding";
import { EMPTY_PUBLIC_MERCHANTS, SHOWCASE_DASHBOARD_PATH, normalizePublicMerchants } from "@/lib/merchants-showcase";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Merchants Accepting KasGate",
  description: "Find stores that accept payments with KasGate. Merchants opt in and every listing is reviewed.",
  path: "/merchants",
});

export const dynamic = "force-dynamic";

export default async function MerchantsPage() {
  const result = await gatewayRequest<unknown>("/v1/merchants", { query: { limit: 100, offset: 0 } });
  // If the gateway does not have the showcase endpoint yet, show the Founding Merchants section instead of an error.
  const initial = result.ok ? normalizePublicMerchants(result.data) : EMPTY_PUBLIC_MERCHANTS;
  const listStoreHref = merchantCtaHref((await readSessionToken()) !== null, SHOWCASE_DASHBOARD_PATH);

  return (
    <div className="retail-page blockdag-page"><BlockDagBackground /><div className="mx-auto min-w-0 max-w-6xl px-4 py-10" data-merchants-page="">
      <div className="blockdag-hero-copy mb-8 flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <p className="mb-3 text-sm font-medium text-kas-300">The Payment Layer for Humans and AI</p>
          <h1 className="text-2xl font-semibold text-zinc-100 sm:text-3xl">Merchants Accepting KasGate</h1>
          <p className="mt-2 max-w-2xl text-sm leading-relaxed text-zinc-400">
            Stores that chose to be listed here and accept payments with KasGate. Listing is opt in, and every merchant is reviewed before it appears.
          </p>
          <p className="mt-2 text-xs text-zinc-500" data-merchants-directory-note="">
            Looking for pay per call APIs for automated agents?{" "}
            <Link href="/directory" className="text-kas-400 hover:underline">
              Visit the API Directory
            </Link>
            .
          </p>
        </div>
        <Link href={listStoreHref} className="btn-secondary min-h-[44px] whitespace-nowrap" data-merchants-list-store="">
          List your store
        </Link>
      </div>

      <div className="mt-5 mb-8 flex justify-center sm:mt-8" data-hero-powered-by="">
        <PoweredByKaspa />
      </div>
      {initial.total > 0 ? (
        <MerchantsShowcaseExplorer initial={initial} listStoreHref={listStoreHref} />
      ) : (
        <section className="card min-w-0 p-6 text-center sm:p-8" data-merchants-invite="">
          <h2 className="text-xl font-semibold text-zinc-100 sm:text-2xl">Be one of our first featured stores</h2>
          <p className="mx-auto mt-3 max-w-xl text-sm leading-relaxed text-zinc-400">
            Start taking payments with KasGate and choose to show your store here, where shoppers can find you.
          </p>
          <Link href="/onboarding?path=store" className="btn-primary mt-5 min-h-[44px] px-5 py-2.5">
            Sign up to get started
          </Link>
        </section>
      )}
    </div></div>
  );
}
