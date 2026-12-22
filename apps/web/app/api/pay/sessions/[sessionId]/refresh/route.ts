import { isValidSessionId } from "@/lib/kasgate-pay";
import { opsError, proxyPayOpsJson } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/** POST /api/pay/sessions/{sessionId}/refresh -> gateway POST /v1/pay/sessions/{session_id}/refresh. */
export async function POST(request: Request, context: Context): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return opsError("Invalid session id.", 400, "invalid_session_id");
  return proxyPayOpsJson("/v1/pay/sessions/" + encodeURIComponent(sessionId) + "/refresh", {
    method: "POST",
    body: {},
  });
}
