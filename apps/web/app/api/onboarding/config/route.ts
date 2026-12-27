import type { NextResponse } from "next/server";
import type { GuidedOnboardingConfig } from "@/lib/guided-onboarding";
import { proxyOnboardingConfig } from "@/lib/server/guided-onboarding-proxy";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse<GuidedOnboardingConfig>> {
  return proxyOnboardingConfig();
}
