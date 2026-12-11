import type { NextRequest } from "next/server";
import { isValidSessionId } from "@/lib/kasgate-pay";
import { checkRefundRequest, sessionPath } from "@/lib/pay-ops";
import { opsError, proxyPayOpsJson, readOpsBody } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/**
 * POST /api/pay/orders/{sessionId}/refunds -> gateway POST /v1/pay/orders/{session_id}/refunds. Non-custodial: the
 * gateway answers with a pre-filled payout URI and memo that the merchant pays from their own wallet.
 */
export async function POST(request: NextRequest, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return opsError("Invalid session id.", 400, "invalid_session_id");
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkRefundRequest(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson(sessionPath(sessionId) + "/refunds", { method: "POST", bearer: auth.token, body: checked.value });
}
