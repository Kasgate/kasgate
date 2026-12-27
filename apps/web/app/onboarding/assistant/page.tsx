import type { Metadata } from "next";
import { GuidedStoreSetupStart } from "@/components/guided-store-setup-start";
import { hasGuidedSetupDraftInSearch, readGuidedSetupDraftFromSearch } from "@/lib/guided-onboarding";
import { readSessionToken } from "@/lib/server/session";

export const metadata: Metadata = {
  title: "Guided Store Setup",
  description: "Guided Store Setup for WooCommerce and Shopify with staged Testnet checks and explicit approval.",
};

export const dynamic = "force-dynamic";

export default async function GuidedStoreSetupIndexPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const params = await searchParams;
  const draft = readGuidedSetupDraftFromSearch(params);
  const signedIn = (await readSessionToken()) !== null;
  return (
    <GuidedStoreSetupStart
      initialPlatform={draft.platform}
      initialShopifyMode={draft.shopify_mode}
      initialStoreUrl={draft.store_url}
      hasDraftInUrl={hasGuidedSetupDraftInSearch(params)}
      savedStoreUrlInUrl={typeof params.store_url === "string" && params.store_url.trim() !== ""}
      signedIn={signedIn}
    />
  );
}
