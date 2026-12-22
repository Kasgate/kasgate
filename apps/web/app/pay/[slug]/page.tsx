import type { Metadata } from "next";
import { PayLinkCheckout } from "@/components/pay-v2-checkout";
import { isFiatBuyEnabled } from "@/lib/server/fiat-redirect";

export const metadata: Metadata = {
  title: "Pay with KasGate",
  description: "Instant, non-custodial Kaspa checkout with locked-rate fiat pricing.",
  robots: { index: false, follow: false },
};

// Read the runtime env var on every request so the flag follows the server configuration without a rebuild.
export const dynamic = "force-dynamic";

export default async function PublicPaymentLinkPage({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  return <PayLinkCheckout slug={slug} buyKasEnabled={isFiatBuyEnabled()} />;
}
