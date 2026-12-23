import type { NextRequest, NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonOk, readJsonBody, requireStrictSameOrigin } from "@/lib/server/route";
import type { PasskeyOptionsResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;

  const body = await readJsonBody(request);
  const payload: { email?: string } = {};
  if (body && typeof body.email === "string" && body.email.trim()) {
    payload.email = body.email.trim();
  }

  const result = await gatewayRequest<PasskeyOptionsResponse>("/v1/auth/passkey/login/options", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}
