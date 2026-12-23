import type { NextRequest, NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import {
  fromGatewayFailure,
  isAuth,
  jsonError,
  jsonOk,
  readJsonBody,
  requireSession,
  requireStrictSameOrigin,
} from "@/lib/server/route";
import type { PasskeyRegisterVerifyResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const challengeId = typeof body.challenge_id === "string" ? body.challenge_id.trim() : "";
  if (!challengeId) return jsonError("challenge_id is required", 422);
  if (!body.credential || typeof body.credential !== "object" || Array.isArray(body.credential)) {
    return jsonError("credential is required", 422);
  }

  const payload: { challenge_id: string; credential: Record<string, unknown>; label?: string | null } = {
    challenge_id: challengeId,
    credential: body.credential as Record<string, unknown>,
  };
  if (typeof body.label === "string" && body.label.trim()) {
    payload.label = body.label.trim();
  }

  const result = await gatewayRequest<PasskeyRegisterVerifyResponse>("/v1/auth/passkey/register/verify", {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify(payload),
  });
  return result.ok ? jsonOk(result.data, result.status) : fromGatewayFailure(result);
}
