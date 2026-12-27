import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { proxyOnboardingSessionAction } from "@/lib/server/guided-onboarding-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

export async function POST(request: NextRequest, context: Context): Promise<NextResponse> {
  const { id } = await context.params;
  return proxyOnboardingSessionAction(request, id, "verify-ownership");
}
