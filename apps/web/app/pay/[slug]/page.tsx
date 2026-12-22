import type { Metadata } from "next";
import { PayLinkCheckout } from "@/components/pay-v2-checkout";

export const metadata: Metadata = {
  title: "Pay with KasGate",
  description: "Instant, non-custodial Kaspa checkout with locked-rate fiat pricing.",
  robots: { index: false, follow: false },
};

export default async function PublicPaymentLinkPage({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  return <PayLinkCheckout slug={slug} />;
}
