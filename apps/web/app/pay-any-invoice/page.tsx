import type { Metadata } from "next";
import { PayAnyInvoiceClient } from "@/components/pay-any-invoice";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";

const base = pageMetadata({
  title: "Pay any invoice with KAS",
  description:
    "Pay a store's USDC or USDT invoice with KAS. Our swap partner sends the exact amount directly to the store, and KasGate never holds your funds.",
  path: "/pay-any-invoice",
});

// Kept out of search results while the feature is off by default on Mainnet.
export const metadata: Metadata = IS_TESTNET ? base : { ...base, robots: { index: false, follow: false } };

export default function PayAnyInvoicePage() {
  return (
    <div className="mx-auto max-w-2xl px-4 py-10">
      <PayAnyInvoiceClient />
    </div>
  );
}
