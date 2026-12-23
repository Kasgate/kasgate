import type { NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonOk, requireSession } from "@/lib/server/route";
import type { PasskeyListResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET(): Promise<NextResponse> {
  const auth = await requireSession();
  if (!isAuth(auth)) return auth;

  const result = await gatewayRequest<PasskeyListResponse>("/v1/auth/passkeys", {
    bearer: auth.token,
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}
