import type { NextRequest, NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonError, jsonOk, readJsonBody, requireStrictSameOrigin } from "@/lib/server/route";
import type { EmailOtpRequestResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const email = typeof body.email === "string" ? body.email.trim() : "";
  if (!email) return jsonError("email is required", 422);

  const payload: { email: string; display_name?: string | null } = { email };
  if (typeof body.display_name === "string" && body.display_name.trim()) {
    payload.display_name = body.display_name.trim();
  }

  const result = await gatewayRequest<EmailOtpRequestResponse>("/v1/auth/email/request", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}
