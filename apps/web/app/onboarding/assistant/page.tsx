import type { Metadata } from "next";
import { GuidedStoreSetupStart } from "@/components/guided-store-setup-start";
import type { GuidedOnboardingPlatform } from "@/lib/guided-onboarding";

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
  const rawPlatform = typeof params.platform === "string" ? params.platform.toLowerCase() : "";
  const initialPlatform: GuidedOnboardingPlatform = rawPlatform === "shopify" ? "shopify" : "woocommerce";
  return <GuidedStoreSetupStart initialPlatform={initialPlatform} />;
}
