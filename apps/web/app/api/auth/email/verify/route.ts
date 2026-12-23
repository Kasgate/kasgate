import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonError, readJsonBody, requireStrictSameOrigin } from "@/lib/server/route";
import { SESSION_TOKEN_RE, maxAgeFromExpiry, setSessionCookie } from "@/lib/server/session";
import type { EmailOtpVerifyGatewayResponse, EmailOtpVerifyResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const email = typeof body.email === "string" ? body.email.trim() : "";
  const code = typeof body.code === "string" ? body.code.trim() : "";
  if (!email) return jsonError("email is required", 422);
  if (!/^[0-9]{6}$/.test(code)) return jsonError("code must be a 6-digit number", 422);

  const payload: { email: string; code: string; display_name?: string | null } = { email, code };
  if (typeof body.display_name === "string" && body.display_name.trim()) {
    payload.display_name = body.display_name.trim();
  }

  const result = await gatewayRequest<EmailOtpVerifyGatewayResponse>("/v1/auth/email/verify", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!result.ok) return fromGatewayFailure(result);

  const { session_token: token, expires_at: expiresAt, merchant, api_key: apiKey, is_new: isNew } = result.data;
  const maxAge = typeof token === "string" && typeof expiresAt === "string" ? maxAgeFromExpiry(expiresAt) : null;
  if (typeof token !== "string" || !SESSION_TOKEN_RE.test(token) || maxAge === null) {
    return jsonError("The gateway returned an invalid session. Please try again.", 502);
  }

  const responseBody: EmailOtpVerifyResponse = {
    merchant,
    expires_at: expiresAt,
    is_new: Boolean(isNew),
    ...(typeof apiKey === "string" && apiKey ? { api_key: apiKey } : {}),
  };
  const response = NextResponse.json<EmailOtpVerifyResponse>(responseBody, {
    headers: { "Cache-Control": "no-store" },
  });
  setSessionCookie(response, token, maxAge);
  return response;
}
