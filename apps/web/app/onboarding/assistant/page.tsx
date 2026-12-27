import type { Metadata } from "next";
import { GuidedStoreSetupStart } from "@/components/guided-store-setup-start";

export const metadata: Metadata = {
  title: "Guided Store Setup",
  description: "Guided Store Setup for WooCommerce and Shopify with staged Testnet checks and explicit approval.",
};

export const dynamic = "force-dynamic";

export default function GuidedStoreSetupIndexPage() {
  return <GuidedStoreSetupStart />;
}
