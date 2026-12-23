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
import type { StepUpVerifyResponse } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const method = body.method;
  if (method !== "email_otp" && method !== "passkey" && method !== "wallet") {
    return jsonError('method must be "email_otp", "passkey", or "wallet"', 422);
  }

  const payload: Record<string, unknown> = { method };
  if (method === "email_otp") {
    if (typeof body.code !== "string" || !/^[0-9]{6}$/.test(body.code.trim())) {
      return jsonError("code must be a 6-digit number", 422);
    }
    payload.code = body.code.trim();
  } else if (method === "passkey") {
    if (typeof body.challenge_id !== "string" || !body.challenge_id.trim()) {
      return jsonError("challenge_id is required", 422);
    }
    if (!body.credential || typeof body.credential !== "object" || Array.isArray(body.credential)) {
      return jsonError("credential is required", 422);
    }
    payload.challenge_id = body.challenge_id.trim();
    payload.credential = body.credential;
  } else {
    if (typeof body.challenge !== "string" || !body.challenge.trim()) {
      return jsonError("challenge is required", 422);
    }
    if (typeof body.signature !== "string" || !body.signature.trim()) {
      return jsonError("signature is required", 422);
    }
    const pub =
      typeof body.pubkey_hex === "string" && body.pubkey_hex.trim()
        ? body.pubkey_hex.trim()
        : typeof body.public_key === "string" && body.public_key.trim()
          ? body.public_key.trim()
          : "";
    if (!pub) return jsonError("pubkey_hex is required", 422);
    payload.challenge = body.challenge;
    payload.signature = body.signature.trim();
    payload.pubkey_hex = pub;
  }

  const result = await gatewayRequest<StepUpVerifyResponse>("/v1/auth/step-up/verify", {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify(payload),
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}
