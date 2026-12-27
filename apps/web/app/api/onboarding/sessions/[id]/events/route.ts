import type { NextRequest } from "next/server";
import { proxyOnboardingSessionEvents } from "@/lib/server/guided-onboarding-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

export async function GET(request: NextRequest, context: Context): Promise<Response> {
  const { id } = await context.params;
  return proxyOnboardingSessionEvents(request, id);
}
