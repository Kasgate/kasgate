import { isValidPaySessionId } from "@/lib/buyer-receipt";
import { forwardPay, payError, payPreflight } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/** GET /api/pay/receipts/{sessionId} -> gateway GET /v1/pay/receipts/{session_id}. */
export async function GET(_request: Request, context: Context): Promise<Response> {
  const { sessionId } = await context.params;
  if (!isValidPaySessionId(sessionId)) {
    return payError("Invalid session id.", 400, "invalid_session_id");
  }
  return forwardPay("/v1/pay/receipts/" + encodeURIComponent(sessionId));
}

export function OPTIONS(): Response {
  return payPreflight();
}
