import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { BuyerReceiptPageClient } from "@/components/buyer-receipt-page-client";
import { isValidPaySessionId } from "@/lib/buyer-receipt";

export const metadata: Metadata = {
  title: "Tax Receipt",
  description: "Unified order audit and downloadable tax receipt for KasGate Pay.",
  robots: { index: false, follow: false },
};

export const dynamic = "force-dynamic";

export default async function BuyerReceiptPage({
  params,
}: {
  params: Promise<{ sessionId: string }>;
}) {
  const { sessionId } = await params;
  if (!isValidPaySessionId(sessionId)) {
    notFound();
  }
  return <BuyerReceiptPageClient sessionId={sessionId} />;
}
