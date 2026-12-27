import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { OnboardingWizard } from "@/components/onboarding-wizard";
import { guidedReturnPathFromNextGuided } from "@/lib/guided-onboarding";
import { gatewayRequest } from "@/lib/server/gateway";
import { readSessionToken } from "@/lib/server/session";
import { onboardingPathFromQuery } from "@/lib/store-onboarding";
import type { MerchantRead } from "@/lib/types";

export const metadata: Metadata = { title: "Onboarding" };
export const dynamic = "force-dynamic";

export default async function OnboardingPage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const params = await searchParams;
  const initialPath = onboardingPathFromQuery((await searchParams).path);
  const guidedReturnPath = guidedReturnPathFromNextGuided(params);
  const token = await readSessionToken();
  let merchant: MerchantRead | null = null;
  if (token) {
    const result = await gatewayRequest<MerchantRead>("/v1/merchants/me", { bearer: token });
    if (result.ok) merchant = result.data;
  }
  if (guidedReturnPath && merchant) redirect(guidedReturnPath);
  return <OnboardingWizard initialMerchant={merchant} initialPath={initialPath} guidedReturnPath={guidedReturnPath} />;
}
