import type { NextRequest, NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonOk, requireSession, requireStrictSameOrigin } from "@/lib/server/route";
import type { StepUpEmailRequestResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const result = await gatewayRequest<StepUpEmailRequestResponse>("/v1/auth/step-up/email/request", {
    method: "POST",
    bearer: auth.token,
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}
