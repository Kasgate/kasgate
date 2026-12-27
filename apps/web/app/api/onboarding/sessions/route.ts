import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { proxyCreateOnboardingSession } from "@/lib/server/guided-onboarding-proxy";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  return proxyCreateOnboardingSession(request);
}
