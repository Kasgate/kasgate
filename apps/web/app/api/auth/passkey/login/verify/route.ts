import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonError, readJsonBody, requireStrictSameOrigin } from "@/lib/server/route";
import { SESSION_TOKEN_RE, maxAgeFromExpiry, setSessionCookie } from "@/lib/server/session";
import type { SessionIssued, SessionStarted } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const challengeId = typeof body.challenge_id === "string" ? body.challenge_id.trim() : "";
  if (!challengeId) return jsonError("challenge_id is required", 422);
  if (!body.credential || typeof body.credential !== "object" || Array.isArray(body.credential)) {
    return jsonError("credential is required", 422);
  }

  const result = await gatewayRequest<SessionIssued>("/v1/auth/passkey/login/verify", {
    method: "POST",
    body: JSON.stringify({
      challenge_id: challengeId,
      credential: body.credential,
    }),
  });
  if (!result.ok) return fromGatewayFailure(result);

  const { session_token: token, expires_at: expiresAt, merchant } = result.data;
  const maxAge = typeof token === "string" && typeof expiresAt === "string" ? maxAgeFromExpiry(expiresAt) : null;
  if (typeof token !== "string" || !SESSION_TOKEN_RE.test(token) || maxAge === null) {
    return jsonError("The gateway returned an invalid session. Please try again.", 502);
  }

  const response = NextResponse.json<SessionStarted>(
    { merchant, expires_at: expiresAt },
    { headers: { "Cache-Control": "no-store" } },
  );
  setSessionCookie(response, token, maxAge);
  return response;
}
