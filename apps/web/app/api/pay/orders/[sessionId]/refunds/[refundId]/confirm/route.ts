import type { NextRequest } from "next/server";
import { DEMO_DISABLED_CODE, DEMO_DISABLED_MESSAGE, serverDemoFlowsEnabled } from "@/lib/demo-gate";
import { isValidSessionId } from "@/lib/kasgate-pay";
import { checkRefundConfirmRequest, isValidRefundId, sessionPath } from "@/lib/pay-ops";
import { opsError, proxyPayOpsJson, readOpsBody } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string; refundId: string }> };

/** POST /api/pay/orders/{sessionId}/refunds/{refundId}/confirm -> gateway confirm ({tx_hash} | {sandbox_simulate: true}). */
export async function POST(request: NextRequest, context: Context): Promise<Response> {
  // Simulated refund payouts are testnet-10 only; on mainnet every payout must be proven with its L1 tx hash.
  const probe = await readOpsBody(request.clone());
  if (probe?.sandbox_simulate === true && !serverDemoFlowsEnabled()) {
    return opsError(DEMO_DISABLED_MESSAGE, 403, DEMO_DISABLED_CODE);
  }
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { sessionId, refundId } = await context.params;
  if (!isValidSessionId(sessionId)) return opsError("Invalid session id.", 400, "invalid_session_id");
  if (!isValidRefundId(refundId)) return opsError("Invalid refund id.", 400, "invalid_refund_id");
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkRefundConfirmRequest(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson(sessionPath(sessionId) + "/refunds/" + encodeURIComponent(refundId) + "/confirm", {
    method: "POST",
    bearer: auth.token,
    body: checked.value,
  });
}
