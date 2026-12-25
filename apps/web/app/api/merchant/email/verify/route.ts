import type { NextRequest, NextResponse } from "next/server";
import {
  mapGatewayEmailStatus,
  validateEmailOtpCode,
  validateMerchantEmailInput,
  type MerchantEmailVerifyResponse,
} from "@/lib/merchant-email";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonError, jsonOk, readJsonBody, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  const emailCheck = validateMerchantEmailInput(body.email);
  if (!emailCheck.ok) return jsonError(emailCheck.error, 422, "invalid_email");

  const codeCheck = validateEmailOtpCode(body.code);
  if (!codeCheck.ok) return jsonError(codeCheck.error, 422, "invalid_code");

  const result = await gatewayRequest<MerchantEmailVerifyResponse>("/api/merchant/email/verify", {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify({ email: emailCheck.email, code: codeCheck.code }),
  });

  if (!result.ok) {
    const mapped = mapGatewayEmailStatus(result.status, result.code, result.message);
    if (mapped) return jsonError(mapped.error, mapped.status, mapped.code);
    return fromGatewayFailure(result);
  }

  return jsonOk(result.data, 200);
}
