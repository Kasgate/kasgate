import type { Metadata } from "next";
import { PosCounter } from "@/components/pos-counter";

export const metadata: Metadata = {
  title: "POS Counter Mode",
  description: "Full-screen non-custodial Kaspa countertop register with read-only staff PINs.",
  robots: { index: false, follow: false },
};

export default async function PosPage({
  searchParams,
}: {
  searchParams: Promise<{ merchant?: string | string[] }>;
}) {
  const sp = await searchParams;
  const rawMerchant = Array.isArray(sp.merchant) ? sp.merchant[0] : sp.merchant;
  return <PosCounter initialMerchantId={typeof rawMerchant === "string" ? rawMerchant : ""} />;
}
