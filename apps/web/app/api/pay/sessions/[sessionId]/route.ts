import { isValidSessionId } from "@/lib/kasgate-pay";
import { forwardPay, payError, payPreflight } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/** GET /api/pay/sessions/{sessionId} -> gateway GET /v1/pay/sessions/{session_id}. */
export async function GET(_request: Request, context: Context): Promise<Response> {
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return payError("Invalid session id.", 400, "invalid_session_id");
  return forwardPay("/v1/pay/sessions/" + encodeURIComponent(sessionId));
}

export function OPTIONS(): Response {
  return payPreflight();
}
