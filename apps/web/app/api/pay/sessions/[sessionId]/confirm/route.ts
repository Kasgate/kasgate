import { DEMO_DISABLED_CODE, DEMO_DISABLED_MESSAGE, serverDemoFlowsEnabled } from "@/lib/demo-gate";
import { checkConfirmRequest, isValidSessionId } from "@/lib/kasgate-pay";
import { forwardPay, payError, payPreflight, readPayBody } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/** POST /api/pay/sessions/{sessionId}/confirm -> gateway POST /v1/pay/sessions/{session_id}/confirm ({txid} | {simulate: true}). */
export async function POST(request: Request, context: Context): Promise<Response> {
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return payError("Invalid session id.", 400, "invalid_session_id");
  const body = await readPayBody(request);
  if (body === null) return payError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkConfirmRequest(body);
  if (!checked.ok) return payError(checked.error, 422, "invalid_request");
  // Simulated (sandbox) payments are testnet-10 only.
  if ("sandbox_simulate" in checked.value && !serverDemoFlowsEnabled()) return payError(DEMO_DISABLED_MESSAGE, 403, DEMO_DISABLED_CODE);
  return forwardPay("/v1/pay/sessions/" + encodeURIComponent(sessionId) + "/confirm", { method: "POST", body: checked.value });
}

export function OPTIONS(): Response {
  return payPreflight();
}
