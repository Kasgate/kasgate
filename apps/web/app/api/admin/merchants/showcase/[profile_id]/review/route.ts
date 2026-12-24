import type { NextRequest } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonError, jsonOk, readJsonBody, requireSession } from "@/lib/server/route";
import { PROFILE_ID_RE } from "@/lib/merchants-showcase";

export const dynamic = "force-dynamic";

/** POST /api/admin/merchants/showcase/{profile_id}/review -> gateway POST /api/admin/merchants/showcase/{profile_id}/review. */
export async function POST(request: NextRequest, context: { params: Promise<{ profile_id: string }> }): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { profile_id: profileId } = await context.params;
  if (!PROFILE_ID_RE.test(profileId)) return jsonError("Invalid profile id", 422, "invalid_request");
  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);
  if (body.decision !== "approve" && body.decision !== "reject") return jsonError('decision must be "approve" or "reject"', 422, "invalid_request");
  const payload: { decision: "approve" | "reject"; reason?: string } = { decision: body.decision };
  if (body.reason !== undefined && body.reason !== null) {
    if (typeof body.reason !== "string") return jsonError("reason must be text", 422, "invalid_request");
    const reason = body.reason.trim();
    if (reason.length > 300) return jsonError("reason must be 300 characters or fewer", 422, "invalid_request");
    if (reason) payload.reason = reason;
  }
  // The gateway requires a non empty reason when rejecting.
  if (payload.decision === "reject" && !payload.reason) return jsonError("reason is required when rejecting", 422, "invalid_request");
  const result = await gatewayRequest<unknown>("/api/admin/merchants/showcase/" + encodeURIComponent(profileId) + "/review", {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify(payload),
  });
  if (!result.ok) return fromGatewayFailure(result);
  return jsonOk(result.data ?? { ok: true });
}
